# PostgreSQL recovery rotation collection and snapshot classifier

`POSTGRES-RECOVERY-ROTATION-DRYRUN-001` (A7) Phase 1은 명시적인 inventory/evidence snapshot, policy, Human-managed pin snapshot을 deterministic advisory report로 변환한다. 구현은 [`recovery.rotation_dryrun`](../../src/recovery/rotation_dryrun.py)에 있으며, filesystem, PostgreSQL, R2, scheduler 또는 현재 시각을 읽지 않는 Python API다. Phase 2 collection adapter는 별도 [`recovery.rotation_collect`](../../src/recovery/rotation_collect.py)에 있다. Phase 2b one-shot CLI는 [`recovery.rotation_once`](../../src/recovery/rotation_once.py)에 있다. Persistent pin store 또는 deletion executor는 제공하지 않는다.

Retention 기준은 [accepted ADR](../decisions/operational-data-retention-and-archive-boundary.md#recovery-generation-baseline)이다. [Scheduler contract](./postgres-recovery-scheduler.md)의 generation 생성·publish·cadence·retry·restore behavior는 변경하지 않는다.

## Input과 authority

호출자는 다음 frozen dataclass로 하나의 retention 대상 inventory를 명시한다. Collection 경계, snapshot authority와 verification evidence를 확보하는 책임은 호출자에게 있다. Phase 1은 이를 수집하거나 reference를 dereference하지 않는다. 이 API는 typed in-memory input을 받으며 외부 JSON을 검증·변환하는 adapter가 아니다.

| Input | Required content |
| --- | --- |
| `InventorySnapshot` | `snapshot_id`, `authority_ref`, `generations`, `local_complete`, `r2_complete`, `stable`, `completeness_evidence_ref`, `stability_evidence_ref`, `limitations` |
| `GenerationSnapshot` | `generation_id`, `manifest_sha256`, `completed_at_utc`, `local`, `r2` |
| `VerificationEvidence` | `verifier`, `status`, `evidence_ref`, `generation_id`, `manifest_sha256`, `completed_at_utc`, `verified_at_utc`, `issues` |
| `PinSnapshot` | Human confirmation을 가리키는 `authority_ref`, `confirmed`, 명시적인 `pins` tuple |
| `MilestonePin` | `generation_id` + `manifest_sha256` |
| `RetentionPolicy` | `recent=8`, `daily=7`, `weekly=4`, `monthly=3` |

`generation_id`는 A1과 같은 safe identifier이고 manifest SHA-256은 정확한 manifest bytes의 lowercase 64-character digest다. Timestamp는 A1과 같은 second-precision `YYYY-MM-DDTHH:MM:SSZ`다. `completed_at_utc`는 검증된 A1 manifest field이며 generation 이름, object modification time, collection time 또는 verification time에서 추정하지 않는다. `verified_at_utc`는 해당 evidence의 검증 시점이며 completion보다 이르면 충돌이다.

`local`은 A1 `recovery.postgres_artifact.verify_generation`의 성공 결과에 bind한다. 이는 manifest contract, generation identity, timestamp, custom dump, size, dump checksum과 checksum file의 일치를 검증한 결과다. `r2`는 A2 `recovery.r2_publish.verify_remote_generation`의 성공 결과에 bind한다. A2는 독립적으로 GET/read-back한 manifest/checksum/dump를 materialize하고 A1 verification 및 local과의 manifest/checksum bytes·dump checksum 일치를 확인한다. Phase 1은 두 함수를 호출하지 않는다.

두 evidence 모두 `status="PASS"`, 비어 있지 않은 `evidence_ref`, 빈 `issues`, generation과 일치하는 ID/digest/completion timestamp, 유효한 verification timestamp를 가져야 `verified`로 분류한다. Missing 또는 failed evidence, unsupported verifier, invalid timestamp, missing reference는 `keep_unverified`다. R2 LIST, object existence, ETag, manifest의 `verification_status`, scheduler의 요약 PASS 문자열은 이 evidence를 대체하지 않는다.

A1/A2의 기존 return object 자체에는 모든 binding field가 들어 있지 않다. Phase 2 collector는 실제 verifier 결과와 그 검증 대상 manifest bytes, timestamp, 안정성 관찰을 연결한다. Phase 1의 `VerificationEvidence`는 그 연결을 명시하는 caller-supplied attestation이다. `evidence_ref`나 digest가 존재한다는 사실만으로 실제 artifact 검증, source authenticity 또는 current production health를 증명하지 않는다. Synthetic tests의 PASS도 실제 inventory evidence가 아니다.

`local_complete`, `r2_complete`, `stable`은 정확한 `True`여야 하며 대응 evidence reference가 필요하다. `None`, `False`, 누락된 authority/reference는 전체 candidate set을 차단한다. `limitations`는 report에 그대로 남기는 관찰 한계다. Completeness 또는 stability를 부정하는 한계가 있으면 호출자는 대응 state를 `True`로 전달해서는 안 된다. Collector의 pagination, concurrent change, verification binding과 안정성 확보 방법은 아래 Phase 2 contract를 따르며 별도 Fresh-context review 대상이다.

Confirmed empty pins는 `PinSnapshot(authority_ref="<human-evidence-reference>", confirmed=True, pins=())`다. `pins=None`, missing authority 또는 미확인 `confirmed`는 empty list와 다르며 전체 candidate set을 차단한다. Pin은 매칭되는 verified generation이 있어야 한다. Missing/ambiguous generation, manifest mismatch, invalid binding, conflicting pins 또는 unverifiable pinned generation도 전체 set을 차단한다. 정상적으로 확인된 다른 pin의 `keep_milestone` reason은 advisory report에 보존한다.

## Deterministic retention

현재 지원하는 policy는 integer `8/7/4/3`뿐이다. 다른 값이나 bool/float quota는 `ValueError`로 거부한다. Policy를 암묵적으로 바꾸거나 TTL로 치환하지 않는다.

1. Verified generation을 `completed_at_utc` 내림차순, 동률이면 `generation_id` 오름차순으로 정렬한다.
2. 최신 8개에 `keep_recent`를 부여한다. `6-hourly`는 count-based latest-8이며 48-hour TTL이 아니다.
3. Verified generation이 있는 최근 observed UTC date 7개, ISO week-year/week 4개, calendar month 3개를 고른다. Empty bucket은 quota를 소비하지 않는다.
4. 각 bucket에서 같은 정렬의 첫 generation 하나에 `keep_daily`, `keep_weekly`, `keep_monthly`를 부여한다.
5. Matching explicit pins에 `keep_milestone`을 부여하고 모든 keep reason의 합집합을 보존한다.

`keep_unverified` generation은 calendar representative나 recent quota를 소비하지 않으며 age/count만으로 candidate가 되지 않는다. Duplicate generation ID는 동일 bytes로 반복되어도 ambiguous inventory로 취급한다. 두 row를 모두 report에 남기고 전체 candidate set을 차단한다. Evidence의 ID/digest/completion binding mismatch, PASS와 nonempty issues의 충돌, completion보다 이른 verification도 `conflicting_verification_evidence`로 전체 set을 차단한다.

모든 global prerequisite가 충족되고 verified이며 keep reason이 없는 generation에만 `eligible_for_rotation`을 부여한다. Global blocker가 있으면 이 generation은 `rotation_blocked`이고 `advisory_candidates`는 항상 비어 있다. 보존 대상은 기존 keep reason을 유지한다. Candidate가 비었다는 사실은 PASS 판정이 아니다.

## API와 report

```python
from recovery.rotation_dryrun import RetentionPolicy, classify_snapshot, render_report

# inventory and pins are explicit, caller-supplied typed snapshots.
report = classify_snapshot(inventory, policy=RetentionPolicy(), pins=pins)
report_json = render_report(report)
```

`classify_snapshot`은 input을 변경하지 않고 dictionary를 반환한다. `render_report`는 canonical JSON string과 마지막 newline만 반환하며 파일에 쓰거나 command를 출력·실행하지 않는다. Test fixture 구성 예시는 [`test_rotation_dryrun.py`](../../tests/recovery/test_rotation_dryrun.py)에 있다.

| Report field | Meaning |
| --- | --- |
| `contract_version` | `postgres-recovery-rotation-dryrun/v1` |
| `advisory_only` | 항상 `true`; destructive authority가 아님 |
| `input_sha256` | 정규화한 inventory/evidence, policy, pins의 SHA-256; authenticity proof가 아님 |
| `newest_order`, `policy` | 적용한 정렬 및 retention quota |
| `inventory`, `pins` | Snapshot/pin authority, completeness/stability state와 evidence reference, limitations |
| `candidate_set_status` | `advisory` 또는 `blocked`; production dry-run PASS/FAIL이나 A7 closure 상태가 아님 |
| `candidate_set_blocking_reasons` | 전체 candidate set 차단 reason 목록 |
| `generations` | 원래 binding/evidence, `verification`, `verification_reasons`, 모든 `classifications` |
| `advisory_candidates` | Advisory ID/digest bindings만 포함하며 path/object key/deletion command는 없음 |

Generation rows는 ID, manifest digest, normalized evidence 순서로 정렬한다. Pins, issues, limitations 및 reason 목록도 정규화하므로 같은 input의 enumeration 순서와 실행 시각은 report bytes에 영향을 주지 않는다. Report에는 생성 시각을 추가하지 않는다.

Report는 caller가 제공한 reference와 metadata를 보존한다. 실제 운영 input/report는 private evidence로 다루며 credentials, raw dataset, private provider detail을 input에 넣거나 public fixture·durable public note에 복사하지 않는다. Public validation은 synthetic identifiers와 references만 사용한다.

## Phase 2 collection API

`collect_inventory(...)`는 explicit `recovery_root`, 새 `attempt_dir`, 주입된 `InventoryStore`, `CollectionAuthority`, `CollectionLimits`, `PinSnapshot`, `snapshot_id`, `evidence_ref`를 받는다. Ambient environment, credential file, production target 또는 pin store를 탐색하지 않는다. Client 구성과 외부 authority 확인은 호출자의 책임이다. API의 reference 문자열은 permission enforcement나 Human approval 자체가 아니다.

`CollectionAuthority`에는 `handoff_ref`, `target_ref`, `r2_read_only_ref`, `local_identity_ref`, `local_write_capable`을 명시한다. Missing reference 또는 미확인 local write capability는 I/O 전에 거부한다. Provider-enforced R2 read-only 권한을 검증한 reference가 필요하며, application이 GET만 호출한다는 이유로 publish credential을 재사용하지 않는다. Local identity가 source에 write capability를 가지면 `local_write_capable=True`로 private evidence에 드러낸다. 이 field는 OS 권한을 변경하거나 capability를 제거하지 않는다.

`CollectionLimits`는 `max_local_entries`, `max_dump_bytes`, `max_local_bytes`, `max_pages`, `max_objects`, `page_size`, `max_page_bytes`다. Local entry limit는 각 directory enumeration에, local byte budget는 각 local pass 전체에, LIST page/object budget는 각 R2 pass에 적용한다. Manifest는 64 KiB, checksum은 256 bytes로 제한한다. Dump는 A2의 기존 supported size boundary를 넘지 않는다. A2 GET은 verified local manifest/checksum/dump bounds를 유지한다. Page/object/byte budget는 wall-clock deadline이 아니며 transport의 시간 제한이나 중단은 별도 execution 환경의 책임이다.

한 호출은 다음 순서를 정확히 한 번 수행한다.

```text
L0 → R0 → V → R1 → L1
```

- `L0`: authoritative root의 `completed` direct children 전체를 열거하고 directory/file identity, size, mtime/ctime, SHA-256을 관찰한다. Source directory는 lexical absolute path의 각 component를 `dir_fd`와 `O_NOFOLLOW`로 연다. Regular file만 bounded read하며 symlink/special file, unsafe ID, duplicate-key/malformed manifest, missing/extra file, inaccessible entry 또는 budget failure를 정상 inventory에서 제외하고 계속 성공으로 표시하지 않는다. 읽은 동일 bytes를 private capture에 새로 기록한다.
- `R0`: `postgres-recovery/v1/` 전체를 첫 token 없이 pagination한다. Generation ID나 `scheduled-*` filter를 사용하지 않는다. Grouping과 exact manifest/dump/checksum key shape는 collector가 소유한다. Configured S3 `key_prefix`는 transport에서 한 번 매핑하고 결과는 portable key로 반환한다.
- `V`: 각 valid capture에서 actual A1 `verify_generation(...)`을 호출한다. A1 PASS가 있으면 actual A2 `verify_remote_generation(...)`을 호출해 독립 GET/read-back과 기존 remote-derived A1 verification을 수행한다. Live source는 이 verification에 다시 전달하지 않는다. Evidence는 exact manifest SHA-256, generation ID, verified completion timestamp, actual verification timestamp, verifier name, PASS/FAIL과 sanitized issue를 보존한다. LIST metadata는 A2 PASS를 만들지 않는다.
- `R1`: 이전 token을 재사용하지 않고 prefix 전체를 다시 pagination한다.
- `L1`: source를 다시 열어 completed inventory와 fingerprints를 비교한다. `staging`은 두 local pass에서 별도 name/type/identity observation으로 남기며 retention quota에 넣지 않는다. Staging 내부 bytes는 읽지 않고 staging 변화 자체를 completed instability로 취급하지 않는다. Staging observation이 실패하면 local completeness를 주장하지 않는다.

`ListObjectsV2` page operation은 기존 S3-compatible signing/transport를 재사용한다. Bucket path와 canonical query를 서명하고 opaque `NextContinuationToken`을 변형 없이 다음 요청에 전달한다. XML/page shape, returned prefix/bucket/count, missing token, repeated/cyclic token, duplicate/unaccountable key, incomplete chain과 budget exhaustion은 fail closed한다. Protocol reference는 [AWS ListObjectsV2](https://docs.aws.amazon.com/AmazonS3/latest/API/API_ListObjectsV2.html)다.

`L0/L1` completed fingerprints 또는 `R0/R1` object metadata가 다르면 `stable=False`다. Partial inventory를 합치거나 새 generation을 기존 snapshot에 편입하지 않는다. Scheduler lock, stop/pause/delay, retry/stabilization loop는 없다. 이 관찰은 여러 page/GET 전체의 transactional snapshot을 증명하지 않으며 관찰 사이에 발생했다 사라진 ABA change를 배제하지 않는다. 한계는 frozen input/report에 남는다.

Local/R2-only, partial/ambiguous state와 실패한 verification을 보존한다. R2-only generation에는 local authoritative reference가 없으므로 A2 PASS를 부여하지 않는다. LIST file set/size와 capture가 충돌하면 R2 completeness를 주장하지 않는다. Required A1/A2 evidence가 하나라도 없거나 FAIL이면 adapter가 `InventorySnapshot.authority_ref=None`으로 collection attestation을 보류한다. Phase 1의 기존 `inventory_authority_missing` blocker와 `required_verification_authority_missing` limitation이 전체 candidate set을 차단한다. 원래 handoff reference와 개별 evidence는 private evidence에 남는다. Phase 1 classification/retention semantics는 변경하지 않는다.

## Private capture와 replay

`attempt_dir`는 authoritative recovery root와 ancestor/descendant 관계가 없는 새 private directory여야 한다. 기존 directory를 재사용하거나 output을 overwrite하지 않는다. Directory는 `0700`으로 새로 생성하며 source file/permission/ownership은 변경하지 않는다. Parent destination은 호출자가 미리 승인한 trusted private boundary여야 한다. Collector는 다음 파일을 exclusive create한다.

| Artifact | Role |
| --- | --- |
| `captures/<generation_id>/...` | L0에서 실제 읽은 manifest/checksum/dump bytes; A1/A2 local reference |
| `input.json` | `postgres-recovery-rotation-collection/v1` envelope의 frozen Phase 1 inventory, pins, accepted policy |
| `report.json` | Phase 1 `render_report` 결과; advisory classification |
| `evidence.json` | Authority/limits, observation 시각과 `L0/R0/V/R1/L1`, staging, private references, input/report digest |

`evidence_ref`는 이 attempt의 private `evidence.json` reference로 지정한다. `#V/<generation_id>/local`과 `/r2`는 `V` row의 verifier evidence를, `#completeness`와 `#stability`는 두 pass 및 issue 비교를 가리키는 논리적 selector다. Raw keys, target mapping, pin input, capture와 generated artifacts는 private operational evidence이며 public repository나 `dev-notes`에 commit하지 않는다. Public evidence에는 revision, synthetic validation/review 결과, sanitized aggregate와 private reference만 남긴다.

Collector는 capture를 삭제하거나 정리하지 않는다. 예외로 중단된 attempt도 partial private directory를 남길 수 있으며 재사용/자동 retry하지 않는다. 기존 A2 내부 temporary verification materialization의 lifecycle은 유지한다. Source recovery generation과 R2 object에는 mutation을 수행하지 않는다.

`replay_frozen_input(payload)`는 JSON string을 받아 동일한 Phase 1 report string을 반환한다. Filesystem, network, PostgreSQL, scheduler, clock을 읽지 않는다. Duplicate JSON key와 unsupported envelope는 거부한다. Frozen input은 caller-supplied attestation이며 replay 성공이나 artifact hash가 source authenticity를 증명하지 않는다. 같은 frozen input의 report는 collection 이후에도 동일하며 input enumeration 순서에도 독립적이다.

## Phase 2b one-shot caller

`recovery.rotation_once`는 Linux production용 root-side one-shot entrypoint와 privilege-drop 뒤의 worker를 제공한다. 별도 persistent launcher, service, user, ACL 또는 credential을 설치하지 않는다. 현재 구현/fixture validation은 production execution grant가 아니다. Phase 3 production execution에는 별도로 승인된 read-only handoff와 exact scope에 대한 Human grant가 필요하며, exactly-one production attempt는 그 authority에 한정된다. 이 구현은 A8 선택이나 destructive recovery rotation/delete를 승인하지 않는다.

### Reviewed execution input

Operator는 별도 Human grant의 immutable revision과 exact private target/runtime 값을 JSON stdin으로 전달한다. CLI는 credential 값을 argv로 받지 않는다. `ExecutionPlan.parse(...)`는 unknown/duplicate field, missing binding, invalid limits와 incompatible scheduler baseline을 거부한다. Private execution input을 public fixture 또는 tracked docs에 복사하지 않는다.

| JSON field | Contract |
| --- | --- |
| `code_root`, `revision` | Caller를 포함하는 reviewed/merged revision의 root-controlled independent clean checkout와 full commit SHA |
| `grant_ref` | `<40-character grant commit>:A7-PHASE3-PROD-READONLY-HANDOFF-01`; prepared planning commit 또는 mutable `main`을 grant로 사용하지 않는다 |
| `recovery_root`, `evidence_parent` | Grant의 lexical absolute source/private destination. 서로 및 code root와 ancestor/descendant 관계가 없어야 한다 |
| `attempt_id` | Grant의 한 attempt 이름. `snapshot_id`와 동일하며 `attempt_dir=evidence_parent/attempt_id`, `evidence_ref=attempt_dir/evidence.json`이다 |
| `reader_env` | Approved root-only reader source. Basename은 `recovery-r2-readonly.env`이며 writer source를 선택하지 않는다 |
| `endpoint`, `bucket` | Approved reader target. `load_recovery_r2_config(...)`의 normalized endpoint/bucket과 정확히 비교한다. Region은 `auto`, prefix는 empty다 |
| `uid`, `gid` | Existing `pmts` identity의 approved numeric IDs |
| `limits` | Existing `CollectionLimits`의 exact handoff budgets. Caller가 discovery/자동 완화하지 않는다 |
| `tool_sha256` | `/usr/bin/python3.12`, `/usr/bin/setpriv`, `/usr/bin/timeout`, `/usr/bin/git`, `/usr/bin/systemctl`의 approved binary SHA-256 mapping. Credential hash는 수집하지 않는다 |
| `scheduler_properties` | `pmts-postgres-recovery.timer`와 `.service`의 approved stable `systemctl show` property mappings |
| `scheduler_sha256` | 위 두 unit의 `FragmentPath` 및 모든 `DropInPaths`에 대한 approved file SHA-256 mapping |

Scheduler mappings에는 `LoadState=loaded`, `NeedDaemonReload=no`, `FragmentPath`, `DropInPaths`, `UnitFileState`가 필요하다. Timer에는 `ActiveState=active`, `UnitFileState=enabled`, `TimersCalendar`가 필요하다. `TimersCalendar`는 `systemctl show`의 `{ OnCalendar=<expression> ; next_elapse=<time> }` representation에서 configured `OnCalendar` expression만 비교한다. Transient `next_elapse` progression은 허용하고 cadence 변경은 거부한다. 여러 calendar는 JSON string 안에서 newline으로 구분하며, 실제 output의 반복 `TimersCalendar=` record를 모두 보존해 순서와 무관하게 비교한다. Empty/unknown representation과 다른 property의 중복은 fail closed한다. Service에는 `User=pmts`, `Restart=no`가 필요하다. Transient timestamp/PID가 포함되는 `ExecStart`/실행 시각을 stable property로 사용하지 않는다. Unit bytes와 loaded config의 reload state를 함께 확인한다. 정상 oneshot 실행 중의 service `active`/`activating` 또는 idle `inactive`를 허용하며 failed/deactivating 상태는 거부한다. Scheduler lock이나 mutation은 없다.

`grant_ref` 문자열과 file metadata는 Human approval 또는 provider permission의 cryptographic proof가 아니다. Reviewed grant는 위 target, `pmts-postgres-recovery-reader`의 provider-enforced read-only authority, local write capability, confirmed-empty pins를 명시해야 한다. `CollectionAuthority`는 같은 immutable reference에 `#target`, `#reader`, `#local-identity`를, `PinSnapshot`은 `#pins-none`을 bind한다. 이 selector들의 의미도 grant에 보존한다. `local_write_capable=True`, `confirmed=True`, `pins=()`를 명시적으로 구성한다.

Caller가 없는 과거 Phase 2 revision을 새 caller 실행 revision으로 가장하지 않는다. Phase 2b review/merge 뒤 private finding-resolution sync와 별도 Phase 3 review에서 exact new code revision/root와 위 execution input을 고정해야 한다. 이 문서는 production checkout 교체나 새로운 grant를 승인하지 않는다.

### Launch and preflight boundary

아래는 placeholder를 사용하는 invocation shape다. 실제 실행은 별도 granted handoff 이후에만 가능하다. Root operator는 trusted Python과 trusted approved checkout에서 시작해야 한다. 이미 import한 bootstrap code 자체의 신뢰를 같은 process의 사후 검사로 증명할 수는 없다.

```bash
/usr/bin/env -i PATH=/usr/bin:/bin LANG=C.UTF-8 LC_ALL=C.UTF-8 TZ=UTC \
  PYTHONPATH=<approved-code-root>/src \
  /usr/bin/python3.12 -S -B -P -u -m recovery.rotation_once \
  < <reviewed-private-execution-input.json>
```

`_ancestors()`로 검사하는 code root, trusted tool, scheduler file, evidence parent, reader source의 모든 ancestor에는 공통 invariant를 적용한다. 각 ancestor는 directory이고 root-owned여야 하며 group/other write permission이 없어야 한다. Ancestor group ID는 제한하지 않는다. Protected object 자체에는 별도 owner/group/mode contract를 적용한다. `_trusted()`로 검사하는 code/control tree, trusted tool, scheduler file, reader source의 strict `root:root` 및 group/other write 금지와 아래 object별 추가 조건은 그대로 유지한다.

Root stage는 ambient environment 없이 다음을 검사한다.

- Code root와 `.git`를 포함한 control tree는 root-owned이며 group/other-writable 또는 symlink entry가 없어야 한다. HEAD/root/clean status, ignored/untracked absence, skip-worktree/assume-unchanged absence, alternate object store absence와 실제 module path를 검사한다. Source inventory와 disjoint한 code tree만 탐색한다.
- Python 3.12, exact executable, `-S -B -P -u`, approved binary digests와 trusted tool ancestors, existing `pmts` numeric identity를 확인한다.
- Approved scheduler properties/unit bytes, private evidence parent metadata와 capacity, attempt path 부재를 확인한다. Evidence parent는 prepared `root:pmts / 0770` directory다. Owner는 uid `0`, group은 approved `pmts` gid이며 ancestors는 root-controlled다. Mismatch를 ownership/permission mutation으로 repair하지 않는다.
- Reader source는 trusted ancestors 아래 root:root `0600` single-link regular file이어야 한다. No-follow descriptor와 before/after metadata를 검사하고 exact five-key `PMTS_RECOVERY_R2_*` allowlist를 parse한다. Shell sourcing, quote/expansion, comments, duplicates, optional prefix, unknown key를 허용하지 않는다. Endpoint/bucket/region validation에는 network I/O가 없다.

Root는 `umask 0077` 뒤 reader values와 `PATH`, `LANG`, `LC_ALL`, `TZ`, `TMPDIR=evidence_parent`, `PYTHONPATH=code_root/src`만 담은 child environment를 구성한다. `setpriv --reuid=pmts --regid=pmts --clear-groups --inh-caps=-all --ambient-caps=-all --bounding-set=-all --no-new-privs` 뒤 `timeout --signal=TERM --kill-after=30s 30m`과 `/usr/bin/python3.12 -S -B -P -u`로 worker를 한 번 실행한다. Credential 값은 argv에 없다.

Worker는 root가 연 read-only reader descriptor를 상속하고 `/proc/self/fd`, root owner/mode, exact source path, config/environment bytes 일치를 검사한다. `--worker`만 직접 호출하거나 임의 환경으로 root source 검사를 우회할 수 없다. Descriptor 번호는 secret이 아니다. Root-only file과 privilege drop은 same-UID environment exposure를 제거하지 않으며 provider read-only credential authority와 구분한다.

Worker는 uid/euid/gid/egid, empty supplementary groups, `NoNewPrivs=1`, zero inheritable/permitted/effective/bounding/ambient capabilities, evidence parent에 대한 `pmts` read/write/traverse access, source root read/traverse 및 no-write, `completed`/`staging` read/traverse/write capability를 확인한다. 이 단계는 metadata/access checks만 하며 children을 열거하지 않는다. Code/runtime/scheduler/evidence/capacity를 다시 검사한 뒤 evidence parent directory descriptor에 nonblocking `flock`을 잡고 attempt absence/capacity를 마지막으로 확인한다. 이는 같은 caller의 중복 진입 방지이며 scheduler coordination lock이나 persistent lock file이 아니다.

Client construction과 authority/pins/limits binding까지 성공한 뒤 단 한 번 `collect_inventory(...)`를 호출한다. 이 invocation이 attempt 시작이다. 그 전 failure는 R2 LIST/GET, `completed`/`staging` enumeration, attempt directory 생성 없이 종료한다. Collector가 attempt directory를 exclusive create하며 기존/partial directory는 재사용하지 않는다. 자동 repair, retry, limit relaxation, replacement attempt 또는 connectivity smoke를 수행하지 않는다.

### Filesystem headroom

Caller는 A2의 두 `TemporaryDirectory`가 모두 evidence parent를 사용하도록 clean `TMPDIR`와 `tempfile.tempdir`를 고정한다. Collector의 L0 capture는 `L=max_local_bytes` 이하이고, sequential A2 verification의 peak에는 stabilized local generation과 remote generation 두 개가 동시에 존재한다. 각각 dump `D=max_dump_bytes`, manifest `65536`, checksum `256` bytes 이하이다.

최종 `input.json`/`report.json`/`evidence.json` 합계의 enforced byte budget은 다음과 같다. `N=max_local_entries`, `O=max_objects`, `P=max_pages`, `Q=max_page_bytes`다.

```text
B = 6 * (2*N*(N+1)*255 + 2*P*Q + (N+O)*65536)
K = 4*N + 15
payload_bytes = L + 2*(D + 65536 + 256) + B
attempt_allocation_bytes = payload_bytes + K*allocation_block
attempt_blocks = ceil(attempt_allocation_bytes / allocation_block)
residual_floor_blocks = ceil(filesystem_data_blocks / 20)
require available_blocks >= attempt_blocks + residual_floor_blocks
required_inodes = K
```

`B`는 두 local name inventory의 filesystem name budget (`255` bytes), 두 LIST pass의 page budget, 각 local/remote generation에 manifest-sized metadata allowance를 배정하고 JSON escaping의 최대 6배 팽창을 반영한 output ceiling이다. 모든 가능한 metadata가 항상 이 ceiling에 들어간다는 보장은 아니다. Collector의 새 optional `max_output_bytes`가 serialized UTF-8 세 파일 합계를 쓰기 **전에** 검사하므로 oversized metadata는 attempt failure가 되고 cap을 초과해 쓰지 않는다. API default `None`은 기존 Phase 2 호출의 동작을 보존하지만 one-shot caller는 항상 `B`를 전달한다. 이 cap은 private `evidence.json`에도 기록한다.

`K`는 최대 N capture directories와 3N files, attempt/captures directories, 두 A2 temporary roots/generation directories/각 3 files, 세 output files의 합계다. Node마다 allocation block 하나를 추가하는 것은 payload/file/directory allocation rounding allowance이며 complete XFS metadata bound가 아니다. 모든 ceiling은 integer arithmetic으로 계산한다.

Supported profile은 Linux 64-bit little-endian `x86_64`/`aarch64`의 XFS, read-write/no-quota mount, `4096`-byte data/directory blocks, realtime volume 및 destination realtime inheritance 부재다. Evidence parent를 `O_RDONLY|O_DIRECTORY|O_NOFOLLOW`로 열고 `lstat`/`fstat` identity를 확인한다. `/proc/self/fdinfo`의 `mnt_id`로 `/proc/self/mountinfo`의 exact mount를 선택해 device/type/`rw`/`noquota`를 확인한다. `XFS_IOC_FSGEOMETRY_V1`은 data block size/count와 realtime 부재를, `FS_IOC_FSGETXATTR`는 destination의 `REALTIME`/`RTINHERIT` 부재를 확인한다. 두 ioctl은 read-only metadata 조회이며 source inventory에 접근하지 않는다. Unsupported ABI/profile, missing/ambiguous mount, ioctl failure, quota/accounting 활성화는 fail closed한다. Mount/device 이름이나 이전 free-block count를 code 또는 public configuration에 고정하지 않는다. Read-only ioctl layout은 [XFS geometry ABI](https://github.com/torvalds/linux/blob/v6.6/fs/xfs/libxfs/xfs_fs.h)와 [Linux fsxattr ABI](https://github.com/torvalds/linux/blob/v6.6/include/uapi/linux/fs.h)를 따른다.

같은 descriptor의 execution-time `fstatvfs`에서 XFS userspace-available `f_bavail`과 inode availability `f_favail`을 사용한다. Block units와 counter consistency를 확인하고 `f_favail >= K`를 요구한다. Residual floor의 denominator는 geometry의 전체 data blocks다. Internal log를 제외할 수 있는 `statvfs.f_blocks`로 대체하지 않는다. XFS의 [userspace free-space reporting](https://github.com/torvalds/linux/blob/v6.6/fs/xfs/xfs_super.c#L775-L834)과 [low-space thresholds](https://kernel.googlesource.com/pub/scm/linux/kernel/git/torvalds/linux/+/906dde0f355bd97c080c215811ae7db1137c4af8/fs/xfs/xfs_mount.c#498)를 engineering 근거로 5% residual floor를 별도로 남긴다. 이는 conservative XFS-derived low-space safety floor이며 exact metadata worst-case formula나 production kernel의 byte-for-byte proof가 아니다. Unknown/부족한 capacity는 attempt start 전에 fail closed한다. Source inventory를 미리 열어 actual dump size로 budget을 낮추지 않는다.

이 check는 filesystem reservation, quota guarantee 또는 post-preflight ENOSPC impossibility proof가 아니다. Scheduler를 포함한 concurrent filesystem activity로 preflight 이후 ENOSPC, timeout 또는 other I/O failure가 발생할 수 있다. 그런 attempt는 partial evidence를 보존하고 retry하지 않는다. Synthetic tests는 고정된 byte/block/node 수치와 5% ceiling 경계, supported/unknown profile, 두 A2 copy accounting, output-cap failure, real collector + fake transport + replay를 검증한다. Live production profile/capacity 검증이나 Phase 3 grant를 대신하지 않는다.

### Sanitized exit contract

| Exit | Operator output | Meaning |
| --- | --- | --- |
| `0` | `attempt_finished_advisory` | Collection report가 advisory. A7 PASS나 grant 판정이 아니다 |
| `1` | `attempt_started_blocked_or_failed` | Invocation 이후 blocked report 또는 exception. Attempt 재사용 금지 |
| `2` | `preflight_failed_attempt_not_started` | Invocation 이전 failure. Inventory I/O/attempt directory 생성 없음. Drift를 repair하지 말고 planning으로 돌아간다 |
| `3` | `attempt_state_unknown_no_retry` | Launcher/timeout/abnormal termination 때문에 시작 여부를 확립할 수 없음. Non-consumption으로 추정하거나 retry하지 않는다 |

Root는 child stderr를 노출하지 않고 child의 fixed status/exit pair만 인정한다. Provider response, raw exception, credential/path/config detail은 출력하지 않는다. Root process 자체가 강제 종료되어 status가 없으면 역시 attempt non-consumption을 추정하지 않는다.

Phase 2b implementation → canonical validation/CI → separate Fresh-context review → Human merge decision → reviewed PR merge → private finding-resolution sync → separate Phase 3 Fresh-context read-only review 이후에만 Human Gate/production grant를 검토한다. Human Gate scope는 live reader credential use와 Phase 3 first production inventory I/O다. `Pre-Gate Merge Allowed: Yes`는 이 prerequisite의 reviewed merge만 허용하며 Human Gate는 계속 Pending이다.

## Phase 3 preconditions

Phase 2/2b implementation과 synthetic validation은 production access 또는 A7 closure를 승인하지 않는다. 별도 read-only Fresh-context review와 Human merge decision 뒤에도 Phase 3에는 새로운 explicit production read-only handoff가 필요하다. Handoff는 exact target/root, execution identity, R2 target, provider-enforced read-only credential과 safe injection evidence, Human-confirmed pins, limits, private destination과 정확히 한 collection attempt를 고정해야 한다.

Read-only identity가 있으면 우선 사용한다. Credential/injection, user/group, ownership, permission/ACL, sudo/policy 또는 launcher preparation이 필요하면 별도 authority decision으로 되돌린다. Collector API는 이를 provision하거나 production 준비를 자동 확인하지 않는다. Scheduler는 계속 active한 baseline이며 coordination lock을 획득하지 않는다. Unstable attempt의 추가 실행에는 새 handoff가 필요하다.

A7 전체 `PASS / CLOSED`에는 reviewed/merged Phase 2/2b와 후속 finding-resolution/review 외에도 승인된 Phase 3 actual inventory evidence, deterministic replay, expected retained set의 independent comparison과 unresolved global blocker 부재가 필요하다. Empty candidate set 자체는 PASS가 아니다. Phase 2 완료 시 A7은 open이며 Phase 3 production handoff/actual dry-run은 별도로 남는다. A8은 선택하거나 시작하지 않는다.

## Validation과 completion boundary

```bash
poetry run pytest tests/recovery/test_rotation_dryrun.py tests/recovery/test_rotation_collect.py tests/recovery/test_rotation_once.py tests/steam/ingest/test_s3_compat.py
./scripts/check.sh
git diff --check
```

Focused tests는 latest-8, sparse observed buckets, ISO week-year, 대표 generation, overlapping reasons, timestamp ties/input permutations, invalid/conflicting verification, pin authority와 binding failure, incomplete/unstable inventory, empty-but-blocked report를 검증한다. I/O guard test는 classifier와 renderer가 filesystem/network/process operation 또는 destructive operation을 호출하지 않는지 확인한다.

Phase 2b tests는 `tests/recovery/test_rotation_once.py`와 collector integration test에서 non-inventory preflight failure, exact binding, exactly-one invocation, credential/environment rejection, capacity/output caps와 sanitized exit를 검증한다. Linux privilege/runtime probes는 synthetic seams를 사용하며 실제 production credential, launcher 또는 inventory를 실행하지 않는다.

Phase 2 tests는 synthetic source와 fake HTTP transport에서 actual A1/A2 호출, exact-bytes binding, full-prefix pagination, malformed response/token/budget failure, source 변화, pin authority와 replay를 검증한다. Production access나 current inventory evidence를 사용하지 않는다.

Phase 1/2/2b 구현·fixture validation은 A7 전체 `PASS / CLOSED`가 아니다. Fresh-context review는 별도 read-only session에서 수행한다. 이후 local/R2 collection path review, explicit production read-only handoff, actual current-inventory dry-run evidence가 필요하다. 이 module은 production 접근, scheduler invocation, persistent pin 관리, 실제 rotation 또는 A8 선택·실행을 승인하지 않는다.

## A8 WSL2 one-shot rotation

`POSTGRES-RECOVERY-ROTATION-001`의 네 Gate는 서로 독립된 Human decision이다. 구현, synthetic validation, CI, Fresh-context review와 Human이 결정하는 구현 PR merge는 Gate 이전에 허용된다. Merge만으로 production 권한이 생기지 않는다. 각 Gate에는 승인 범위를 명시한 Human-authored PR comment 또는 review와 exact private execution input이 필요하다.

| Gate | 승인 범위와 선행 조건 |
| --- | --- |
| L1 | Offline legacy inventory 대조와 승인된 A8 revision 설치 후, 지정된 `PARTIAL` 한 건을 정상화하고 A2 PASS를 확인한다. 그 뒤 legacy R2 read-back과 inventory capture를 수행해 L2용 plan을 준비한다 |
| L2 | L1 A1/A2 PASS 이후 작성한 legacy plan의 현행 pins, archive와 exact R2 target을 확인하고 plan digest를 승인한 후 one-shot R2 deletion을 수행한다 |
| D | L2 결과를 확인하고 모든 `R2_ONLY` 또는 `PARTIAL` generation을 해결한 뒤 actual WSL2 dry-run 한 번을 승인한다. A8용 pins를 새로 확인한다 |
| R | Gate D가 생성한 stable advisory report와 보존 집합을 검토하고 exact normal plan의 digest를 승인한다. 첫 rotation 한 번과 사후 검증을 수행한다 |

Gate L1 이후 운영자는 PR에서 승인한 full commit을 별도 root-owned standalone checkout에 설치한다. Checkout과 모든 파일은 root 소유여야 하고 group/other write 권한과 symlink가 없어야 한다. Checkout의 HEAD, index, tracked worktree와 untracked/ignored 파일을 preflight에서 확인한다. 기존 scheduled backup checkout, launcher와 Windows scheduler는 그대로 사용한다. A8은 기존 backup과 같은 authoritative `RecoveryRunLock` path 및 device/inode를 사용한다. A8 도구를 scheduler에 연결하지 않는다. Recurring rotation 및 VHD compaction은 별도 결정이다.

### Private execution input

운영자는 승인된 non-root OS user와 review된 clean environment에서 실행한다. 다음은 module invocation 형식이다. `A8_MODULE`은 아래에 열거한 module 중 하나다.

```bash
env -i PATH=/usr/bin:/bin LANG=C.UTF-8 PYTHONNOUSERSITE=1 \
  PYTHONPATH="<approved-a8-checkout>/src" /usr/bin/python3.12 -B -P \
  -m "$A8_MODULE" < "<approved-private-execution-input>"
```

Module은 command-line argument 없이 strict UTF-8 JSON object 한 개를 stdin으로 받는다. Stdin 상한은 64 KiB다. UTF-16/32, unknown field, duplicate JSON key, invalid type 및 unsupported mode는 차단한다. 모든 path는 absolute lexical path로 전달한다. 입력 원본, archive 대응, snapshot, plan, journal 및 generation-specific output은 private으로 보관한다.

공통 `bindings`와 `runtime` 구조는 다음과 같다.

| Object | Exact fields |
| --- | --- |
| `bindings` | `revision` (full Git SHA), `recovery_root`, `lock_path`, `lock_identity` (두 정수 `[st_dev, st_ino]`), `target` |
| `target` | `endpoint` (normalized HTTPS R2 endpoint), `bucket`, `key_root` (기존 portable recovery key root와 trailing slash). A8의 provider key prefix는 empty다 |
| `runtime` | `code_root`, `uid`, `gid`, `supplementary_gids` (정렬된 numeric IDs), `reader_env`, `private_parent`, `request_seconds`, `schedule`, `limits` |
| `schedule` | `authority_ref`, `utc_slots` (정렬된 UTC `HH:MM:SS`), `valid_until_utc` (UTC timestamp), `guard_seconds` |
| `limits` | `max_local_entries`, `max_dump_bytes`, `max_local_bytes`, `max_pages`, `max_objects`, `page_size`, `max_page_bytes` |
| `pins` | `authority_ref`, `confirmed: true`, `pins` 배열. 각 entry는 `generation_id`, `manifest_sha256`를 담는다 |

`gate_ref`, `approval.reference`와 pin `authority_ref`에는 해당 결정의 PMTS PR comment/review URL을 넣는다. 운영자는 해당 URL의 Human authorship, exact scope 및 current pin confirmation을 확인해 private input에 기록한다. Tools는 offline 상태에서 reference의 형식과 input binding을 검증한다. 기존 A7 confirmed-empty pins는 재사용하지 않는다. Pin 변경 시 이전 plan을 중단한다.

`private_parent`는 execution user 소유의 `0700` directory다. Capture, output 및 temporary verification은 recovery root와 checkout 외부에 둔다. Path ancestor는 신뢰된 root 또는 approved user 관리 아래 유지하며 다른 user의 write, symlink, alias mount 및 concurrent path replacement가 없는지 운영자가 확인한다. `fstatvfs`의 available blocks/inodes로 worst-case capture budget, 두 A2 copies 및 serialized output budget을 합산해 검사한다. 이는 현재 사용 가능량 검사이며 filesystem reservation은 제공하지 않는다.

`reader_env`와 `writer_env`는 지정된 별개 파일이다. 각각 execution user 소유의 regular file, `0600`, single hard link여야 한다. File 내용은 quoting이나 expansion 없이 다음 다섯 `KEY=value` line을 정확히 하나씩 포함한다.

```text
PMTS_RECOVERY_R2_ENDPOINT_URL
PMTS_RECOVERY_R2_BUCKET
PMTS_RECOVERY_R2_REGION
PMTS_RECOVERY_R2_ACCESS_KEY_ID
PMTS_RECOVERY_R2_SECRET_ACCESS_KEY
```

Region은 `auto`를 사용한다. 운영자는 provider-enforced reader 범위와 기존 writer 범위를 검토한다. A8 reader는 LIST 및 verification GET에 사용하고 writer는 DELETE에만 사용한다. 이 도구는 ambient credential을 탐색하거나 writer로 fallback하지 않는다. Credential file, permission, ACL 및 scheduler를 변경해야 하면 별도 승인을 받는다.

운영자는 실행 직전에 실제 Windows scheduler의 fixed UTC slots, catch-up/restart 가능성, 현재 backup 진행 상태와 충분한 guard를 확인한다. 승인 입력에 이 확인의 유효기간을 남긴다. A8은 slot 및 유효기간에 대해 전체 승인 deadline과 guard를 검사한다. D는 lock 없이 관찰하므로 collection 중 inventory가 바뀌면 advisory 근거가 무효가 된다. Transport는 request별 deadline을 적용하고 one-shot supervisor가 전체 deadline을 적용한다. 기본 S3 transport는 기존 호출에서 계속 사용한다.

Supervisor는 fork 전에 `SIGCHLD`를 default로 복원한다. Linux worker는 parent가 종료되면 `SIGKILL`을 받도록 설정한 뒤 parent PID를 다시 확인한다. Supervisor는 `SIGTERM`, `SIGINT`, `SIGHUP`에서 worker를 종료하고 회수를 확인한다. 정상 종료와 유효한 결과를 모두 확인해야 완료로 보고한다. Fork 이후 monitoring 또는 회수 상태가 불명확하면 해당 tool의 unknown 상태로 보고한다.

### A8 transport retry

A8 전용 client는 같은 LIST page 또는 같은 GET object를 2초, 5초 대기 후 최대 두 번 재시도한다. 최초 요청을 포함해 요청당 최대 세 번이다. DELETE, publish, collector 전체와 executor 전체는 재시도하지 않는다.

- 기록·임시 파일 생성·배치·정리 오류는 예외 체인에 통신 오류가 있어도 재시도하지 않는다. 그다음 `__cause__`와 `__context__`에서 `HTTPError`를 찾으면 HTTP 429, 500, 502, 503, 504만 재시도한다. HTTP 오류가 없으면 `URLError.reason`을 포함해 `RemoteDisconnected`, `IncompleteRead`, `ConnectionError` 계열, `TimeoutError`, `SSLEOFError`, `EAI_AGAIN`, `ENETUNREACH`, `EHOSTUNREACH`, `ENETDOWN`만 허용한다. 인증서, local I/O, 크기 초과, XML·metadata·checksum 검증 실패와 미분류 오류는 재시도하지 않는다. 각 시도는 이전 예외 처리 밖에서 시작한다.
- LIST를 포함한 HTTP GET 오류 응답은 request 제한 시간 안에 본문을 읽지 않고 닫는다. 빈 본문과 원래 상태 코드를 전달한다. 각 read 결과가 요청 크기와 남은 `Content-Length` 중 작은 값보다 짧으면 `IncompleteRead`로 처리한다. 단, 이미 받은 byte 수가 상한을 초과했으면 크기 초과로 중단한다. 길이를 모르면 기존 검증을 적용한다.
- `get_file`은 목적지가 이미 있으면 요청 전에 거부한다. 시도마다 목적지와 같은 directory 아래 새 private directory에 처음부터 받는다. 성공하면 `os.link`로 덮어쓰기 없이 배치하고 임시 이름을 지워 최종 link 수를 1로 유지한다. 실패해도 해당 시도의 임시 파일과 directory만 정리한다. 강제 종료 시 private 임시 항목이 남을 수 있으며 기존 UNKNOWN 판정과 evidence 보존 규칙을 따른다.
- 응답 처리가 끝나기 전의 request timeout은 재시도할 수 있다. LIST를 포함한 GET 응답을 잘림 없이 정상 처리한 뒤 정리 중에 요청 시간만 만료되면, 기존 실행 상한이 복원되고 유효한 경우에만 재요청 없이 공용 client의 검증을 계속한다. 중첩된 만료에 원래 오류나 종료 예외가 있으면 이를 보존한다. Transport와 재시도 loop는 가장 이른 execution 또는 lock deadline을 연장 없이 유지한다. 이 상한이 만료되면 원래 오류나 request timeout에 우선해 중단한다. 각 시도 전과 대기 전후에 상한을 확인한다. 대기도 기존 상한에 포함하며 종료 signal은 재시도하지 않는다.
- `private_parent/<attempt_id>.retries.jsonl`이 이미 있으면 요청 전에 거부한다. 첫 재시도 때 attempt directory 밖에 `0600`으로 배타 생성한다. 재시도 직전에 `utc`, `operation`, `classification`만 한 줄씩 추가하고 매번 fsync한다. 1 MiB 상한에 도달하면 기록 실패로 처리한다. 기록 또는 정리에 한 번이라도 실패하면 해당 client는 이후 LIST와 GET을 보내지 않고 executor는 새 DELETE 없이 중단한다.
- 기록 직후 중단되면 줄 수가 실제 재시도 수보다 많을 수 있다. 파일이 없으면 재시도 요청이 없었다. 용량 계산에 기록용 1 MiB와 inode 하나, 임시 directory용 block과 inode 각 하나를 추가한다. 동시에 유지하는 부분 파일은 하나다.

### Gate L1 — PARTIAL 정상화와 legacy verification

`recovery.rotation_legacy`의 `offline` mode는 `mode`, `r2_inventory`, `archive_inventory`, `output`, `max_input_bytes`를 받는다. 승인 문서는 원본 inventory의 schema를 확정하지 않는다. 운영자는 보존한 R2 export와 archive inventory에서 다음 normalized JSON을 private으로 준비하고 원본과 대조한다.

```json
{
  "generations": [
    {
      "generation_id": "<generation-id>",
      "files": [
        {"name": "<artifact-basename>", "size": 1}
      ]
    }
  ]
}
```

실제 entry에는 dump, checksum, manifest 세 역할이 모두 있어야 한다. Tool은 generation ID, file set 및 exact sizes를 비교하고 duplicate나 ambiguous input을 거부한다. Matched, mismatched, R2-only 및 archive-only 대응과 양쪽 normalized source digest를 private 파일에 쓴다. Unmatched entry는 read-back 대상으로 선택할 수 없다.

Gate L1에서는 승인된 단일 generation의 `PARTIAL` 정상화를 먼저 수행한다. Human은 같은 A8 revision과 승인된 R2 target을 대조하고, 기존 writer의 승인된 다섯 값만 주입하는 private 실행 환경을 준비한다. A1, activation preflight, publish를 순서대로 수행하며 각 단계가 PASS일 때만 진행한다. 아래 commands의 generation-specific output을 private으로 유지한다.

```bash
python -m recovery.postgres_artifact verify "<approved-completed-generation>"
python -m recovery.r2_activation preflight "<approved-completed-generation>"
python -m recovery.r2_activation publish "<approved-completed-generation>"
```

`publish`는 기존 `publish_verified_generation()`에 위임한다. Conditional create 및 reconciliation으로 동일한 기존 dump를 보존하고 승인된 누락 artifacts를 publish한다. A2 PASS 뒤에만 정상화로 기록하고 legacy verification을 시작한다. Conflict, failure 또는 unknown result가 있으면 중단하고 별도 Human 결정을 받는다.

`recovery.rotation_legacy`의 `l1` mode는 `mode`, `gate_ref`, `bindings`, `runtime`, `pins`, `archive_root`, `attempt_id`, `max_execution_seconds`, `correspondence`, `targets`를 받는다. `correspondence`는 위 record의 private path이고 `targets`는 matched ID 배열이다. Storage preflight는 전체 선택 대상마다 capture directory 하나와 파일 세 개의 inode를 반영한다. 원본은 `archive_root/<generation-id>/`의 exact three-file set으로 읽는다. 기존 `verify_generation()`은 private copy에서 실행하고 `verify_remote_generation()`은 reader를 사용한다. Verification 전후 archive identity 및 정상화 이후의 current inventory를 대조한다. `verification.json`은 양쪽 PASS인 generation의 exact archive fingerprint/hash, R2 metadata, 원본 correspondence path와 digest를 bind한다. 실패한 entry나 ambiguous snapshot은 해당 실행의 legacy deletion 근거로 사용하지 않는다. Archive 원본에는 write하지 않는다.

정상화 이후에 작성한 `verification.json`으로 Gate L2 승인을 받을 legacy deletion plan을 만든다. Plan에 고정된 기존 generation의 `PARTIAL` 정상화는 허용된 append-only 변경에 포함되지 않는다. L2 결과를 확인한 뒤에도 unresolved `R2_ONLY` 또는 `PARTIAL`이 남아 있으면 Gate D로 진행하지 않는다.

### Gate D — collector와 frozen plan

`recovery.rotation_wsl`은 `mode: "wsl2-collection"`, `gate_ref`, `bindings`, `runtime`, `pins`, `attempt_id`, `max_execution_seconds`를 받는다. `collect_inventory()`를 한 번 호출한다. Collector가 기록한 `input.json`, `report.json`, `evidence.json`은 같은 새 attempt에 남긴다. Caller는 evidence digest를 같은 directory의 `receipt.json`에 기록한다. Exit `0/1/2/3`과 operator status는 위 Sanitized exit contract를 따른다. Writer, systemd, XFS 및 setpriv는 사용하지 않는다.

`recovery.rotation_plan`은 `mode` (`normal` 또는 `legacy`), `bindings`, `pins`, `execution`, `targets`, `source`, `output`, `max_input_bytes`를 받는다. `targets`는 승인에 올릴 exact ID 배열이다. Normal `source`는 Gate D attempt directory이고 legacy `source`는 Gate L1에서 생성한 private `verification.json`이다. `execution`은 `max_deletions`, `max_execution_seconds`, `max_lock_seconds`, `max_new_generations`를 고정한다. 두 mode 모두 `max_new_generations`를 preflight에서 허용할 새 BOTH generation 수의 상한으로 사용한다.

Normal builder는 같은 attempt의 `input.json`, `report.json`, `evidence.json`, `receipt.json`과 `replay_frozen_input()` 결과를 확인한다. Advisory set에서 선택한 generation만 삭제 대상으로 고정한다. Newest verified generation, pins 및 선택하지 않은 generation을 보존한다. Plan은 원본 evidence path와 각 파일의 digest, exact artifact sets, local metadata/SHA-256, R2 metadata와 retained set을 bind한다. Legacy builder는 `verification.json`과 correspondence record의 path/digest를 bind하고, matched file set과 size를 archive/R2 evidence에 대조한다. 기존 non-target inventory 전체를 보존한다. Builder가 생성한 canonical JSON과 SHA-256은 review할 exact plan의 식별자다. 승인은 별도 Human Gate에서 받는다.

### Gates L2 및 R — deletion executor

`recovery.rotation_execute`는 `mode`, `bindings`, `runtime`, `pins_file`, `writer_env`, `plan_file`, `plan_sha256`, `source`, `approval`, `attempt_id`, `max_execution_seconds`를 받는다. `source`에는 frozen plan의 같은 이름 field 전체를 넣는다. Plan, 원본 evidence와 current pin JSON은 `private_parent` 아래의 `0600` files다. `approval`에는 `gate` (`L2` 또는 `R`), `reference`, `plan_sha256`, `execution_input_sha256`를 넣는다. 마지막 값은 `approval` field만 제외한 입력의 canonical JSON SHA-256이다. Canonical JSON은 key sort, ASCII escaping, compact separators, trailing newline 없음으로 정의한다. 운영자는 Human이 원본 evidence binding을 포함한 exact plan과 execution input을 승인했는지 확인한다.

Executor는 lock 전에 원본 evidence와 승인된 target subset으로 canonical plan 전체를 다시 만들고 제출한 bytes와 정확히 대조한다. Normal은 frozen advisory report를 replay하고 legacy는 원본 verification과 correspondence를 대조한다. 현재 inventory를 기준으로 retention을 다시 계산하거나 승인된 target을 늘리지 않는다. 이 binding에는 v2 deletion plan과 v2 legacy verification record를 사용한다.

- Lock 이전에 exact plan digest, identity, bindings, pins, credentials, capacity, schedule을 검증한다. 두 mode 모두 기존 local generation과 R2 object identity가 일치해야 한다. 새 generation은 상한 내의 BOTH이며 양쪽의 exact three-file set과 size가 일치해야 한다. 새 generation 모두와 실제 newest completed generation을 reader로 A1/A2 검증하고, newest의 manifest `created_at_utc`에서 6시간 RPO를 확인한다. 승인된 target 및 retained set을 유지한다.
- Legacy는 각 대상이 여전히 R2-only인지 확인하고 archive file set, identity, size와 SHA-256을 다시 확인한다. Local recovery files와 archive 원본을 보존한다.
- Nonblocking lock을 잡은 뒤 payload verification을 반복하지 않고 complete inventory, pin authority, archive 및 앞서 검증한 모든 identity를 다시 관찰한다. Inventory는 검증한 preflight 관찰과 정확히 일치해야 하며 삭제 단계에서는 executor가 확인한 승인된 삭제만 반영한다.
- Approved targets만 oldest-first로 처리한다. 각 R2 DELETE 전에 전체 recovery prefix의 complete paginated LIST와 local metadata를 exact expected inventory에 대조하고 lock, deadline, schedule, pins 및 RPO를 재확인한다. 각 요청 후 complete LIST에서 대상 key가 사라진 것을 확인하고 expected inventory를 갱신한다. 자체 삭제 중 생기는 intermediate state는 exact comparison으로 확인한다. 정상 plan은 해당 generation의 모든 R2 key가 사라지고 retained generations와 remaining targets를 포함한 local inventory가 일치한 뒤 local files를 개별 unlink하고 generation directory를 제거한다. Prefix delete, recursive delete, repair 및 resume는 없다. DELETE와 executor 전체는 자동 재시도하지 않는다. LIST와 GET에는 [A8 transport retry](#a8-transport-retry)를 적용한다.
- Shared lock은 cooperating backup process를 조정한다. 최종 관찰과 unconditional DELETE 사이에도 외부 writer가 object를 바꿀 수 있다. 운영자는 실행 window에서 다른 writer가 없음을 확인한다.

| Exit | Operator output | Meaning |
| --- | --- | --- |
| `0` | `plan_completed` | 전체 frozen plan을 처리하고 마지막 inventory 검사를 끝냈다 |
| `1` | `execution_failed` | Confirmed destructive progress 없이 검사를 중단했다 |
| `2` | `execution_partial` | 일부 destructive progress가 확인됐으나 전체 완료를 기록하지 못했다 |
| `3` | `execution_unknown_no_retry` | Remote absence, action result 또는 worker termination 상태를 확정하지 못했다 |

새 private attempt의 `journal.jsonl`에는 각 destructive action의 fsync-backed intent/result, object별 및 generation별 remote absence 관찰, generation completion 및 terminal status를 기록한다. `acknowledged`는 개별 요청 응답이며 R2 absence는 follow-up LIST에서 확인한다. `not_sent`는 intent를 기록한 뒤 precondition에서 중단한 요청이다. Dangling intent, `unknown`, `unconfirmed`, torn record, missing terminal record 또는 process output 유실은 별도 확인 전까지 결과를 확정할 수 없다. Worker를 종료해도 이미 전송한 DELETE의 결과는 확정할 수 없다. Human은 private journal과 현재 inventory를 대조해 결과를 확인한다. 승인되지 않은 재실행, artifact 수정 및 state repair를 차단하고 private journal과 상태를 보존한다.

### 사후 검증과 evidence retention

L2 이후 exact remote absence, archive 보존, 비대상 inventory와 정상화한 generation의 A2 PASS를 확인한다. Gate R 이후 local/R2 inventory, journal, exact target absence, retained/pinned identities 및 newest retained A1/A2와 RPO를 확인한다. 실제 scheduler 결과 및 다음 backup의 건전성은 operator가 별도 관찰한다. Unknown 또는 partial 결과가 있으면 자동 보정 없이 Human decision으로 돌아간다.

Attempt directories, captures, verification copies, plan 및 journal은 private으로 보존한다. Failed attempt directory는 새 실행에 재사용하지 않는다. Cleanup은 보존 기간, 근거 및 exact 삭제 대상을 별도로 승인한 뒤 수행한다. Public PR에는 sanitized evidence와 검증 결과만 남긴다.

## 월간 수동 회차

`recovery.rotation_recurring`은 Human이 매월 16~20일을 목표로 직접 호출한다.
기존 8/7/4/3, pin, 6시간 RPO, 24시간 RTO와 A8의 lock, deadline, transport retry 규칙을 적용한다.
설치, 조회, 삭제는 각각 아래 승인 범위에서만 가능하다. Scheduler에 등록하지 않는다.

### 권한과 실행 준비

- Human이 구현 PR에 직접 게시한 Gate 1 comment에서 승인한 merged revision, 별도 checkout,
  실행 환경, 권한, 만료일을 확인한다. 최초 승인 상한은 2027-06-30이다. 변경 또는 만료 시 재승인받는다.
  Gate 1은 설치와 회차별 pin 확인 절차에 따른 조회를 허용한다. 삭제는 매번 Gate 2가 필요하다.
- 월간 `gate_ref`와 `pins.authority_ref`는 같은 Gate 1 comment URL이다. 이 URL은 절차의 근거다.
  실제 pin 목록과 확인 시각은 회차별 private `request.json`과 `started.json`에 각각 남긴다.
  매번 Human이 현재 목록을 직접 확인한다. 빈 목록도 명시한다.
  유효한 Gate 1 comment는 여러 회차의 조회에 사용할 수 있다. 갱신 뒤에도 과거 Gate 1
  comment는 Gate 2 또는 예외 종료에 사용할 수 없다. 실행하지 않고 끝낸 조회도 이력에 포함한다.
  Gate 2와 예외 종료에는 회차와 역할마다 별도의 새 Human comment가 필요하다.
  Gate 2나 예외 종료에 사용한 URL은 이후 조회의 Gate 1으로도 사용할 수 없다.
- 위 [Private execution input](#private-execution-input)의 WSL2 checkout, 실행 계정, 별도 reader와
  writer, lock, storage 및 private 경계를 그대로 적용한다. 월간 전용 `private_parent`를 하나 정하고
  모든 회차에서 유지한다. 기존 A8 evidence, 원본, checkout 및 다른 자료와 분리한다.
  처음에는 비어 있어야 한다. 동시 작업과 외부 writer를 배제하고 각 실행 전 실제 backup과
  schedule, 남은 공간과 inode를 확인한다. 조회 사본 외에 executor와 사후 검증 사본도 필요하다.
- `schedule.valid_until_utc`는 Human이 확인한 schedule 및 Gate 1 유효 범위 이내로 둔다.
  `utc_slots`와 `guard_seconds`에 실제 backup, 지연 및 재시작 위험을 반영한다.
  조회와 삭제는 각각 전체 시간 예산과 guard가 다음 slot 전에 들어갈 때만 시작한다.
  계정 전체 비용 상한과 청구 기간도 별도로 확인한다.

### Human 실행 순서

각 단계마다 아래 형식으로 private JSON 한 개를 전달한다. `umask 077`을 적용하고
입력 파일은 전용 회차 tree 외부의 안전한 위치에 둔다. 운영 값을 명령행에 직접 넣지 않는다.

```bash
env -i PATH=/usr/bin:/bin LANG=C.UTF-8 PYTHONNOUSERSITE=1 \
  PYTHONPATH="<approved-checkout>/src" /usr/bin/python3.12 -B -P \
  -m recovery.rotation_recurring < "<private-step-input>"
```

공통 최상위 field는 `action`, `round`, `bindings`, `runtime`, `details`다.
`bindings`, `runtime`은 위 A8 표에서 채운다. `round`는 영숫자로 시작하는 새 이름이다.
영숫자와 점, 밑줄, 하이픈을 사용하고 128자 이내로 정한다. 도구가 전용 parent 아래 같은 이름의
새 directory를 만든다. 한 회차에서 같은 설정을 쓴다. UTC 값은 `YYYY-MM-DDTHH:MM:SSZ`로 쓴다.

1. **조회**. `action: "survey"`에 다음 `details`를 채운다. 각 단계의 `confirmation`은 해당 회차와
   새로 확인한 시각을 담는다. 도구는 입력 시점 기준 최근 15분 이내의 확인만 받는다.
   아래 빈 pins는 실제로 보존할 milestone이 없는 경우의 예다.

   ```json
   {
     "gate_ref": "<Gate 1 comment URL>",
     "confirmation": {
       "round": "<same round>",
       "checked_at_utc": "<fresh UTC>",
       "pins": {"authority_ref": "<Gate 1 comment URL>", "confirmed": true, "pins": []}
     },
     "writer_env": "<approved writer file>",
     "execution": {
       "max_deletions": 240,
       "max_execution_seconds": 7200,
       "max_lock_seconds": 1800,
       "max_new_generations": 15
     },
     "expires_utc": "<approved cutoff UTC>"
   }
   ```

   월간 예상 후보 약 160개에 여유를 두어 `max_deletions`를 240으로 예시했다.
   상한이 실제 후보 수보다 작으면 plan 생성이 실패한다. 도구는 대상을 줄이지 않는다.
   Human이 전체 후보와 window를 검토하고 이번 회차의 상한을 정한다.
   만료는 첫 pin 확인부터 최대 72시간이며 추가 backup은 최대 15개다.
   예상 조회 시간은 약 45분이다. 조회에는 reader만 사용한다. 후보가 없으면 plan 생성을 중단한다.

2. **검토와 기록**. `next: review`에서 총량, 삭제, 보존, pin 수, 만료와 일치를 확인한다.
   `cleanup.count`와 `cleanup.bytes`에서 이번 승인에 포함할 이전 dump 사본 수와 합계를 확인한다.
   사본 용량은 dump 파일만 합산한다. 삭제·보존 대상 backup의 용량은 세 파일 기준이다.
   `added`는 조회 시점 이후의 추가분으로 검증 완료 후 갱신된다.
   승인 전 private `plan.json`, `execution.json`, `copies.json`의
   정확한 대상과 조건을 검토한다. `digests.json`의 세 SHA-256과 회차, 직전 회차 결과를
   private rotation log에 함께 commit한다. `execution.json`은 A8의 `approval`만 제외한
   canonical input이다.

   `closed.json`의 dump 상대 경로, inode, mode, 크기, mtime, ctime은 다음 조회 때도 일치해야 한다.
   재시작으로 바뀔 수 있는 `st_dev`는 이 대조에서만 제외한다. 각 dump는 월간 전용 `private_parent`와
   같은 filesystem에 있어야 하고 link 수는 1이어야 한다. 이번 `copies.json`에는 이전 회차별
   `closed.json`의 SHA-256과 조회 시점의 상대 경로 및 `st_dev`를 포함한 전체 파일 identity를 담는다.
   조회 뒤 장치 번호가 바뀌면 실행을 중단한다.

3. **승인**. 현재 pin을 다시 확인한다. 달라졌으면 승인 절차를 멈추고 기존 plan을 폐기한다.
   Human이 같은 구현 PR에 새 Gate 2 comment를 직접 게시한다. 해당 private log commit과
   현재 pin 재확인을 명시하고, 그 commit에 결속된 plan 삭제, 사후 검증 및 exact 이전 사본 정리를
   승인한다. 공개 수치는 개수와 용량으로 제한한다. 세 digest, pin 상세, 경로, ID는 private으로 유지한다.
   두 comment의 작성자, 승인 범위, 실제 commit과 digest 일치 여부는 Human이 직접 대조한다.
   CLI는 offline으로 형식, 같은 PR, comment 재사용과 승인 입력의 일치를 검사한다.

4. **실행**. `action: "execute"`에 아래 `details`를 한 번 전달한다.
   `digests`는 승인된 log commit에서 옮긴다. `confirmation`은 조회보다 늦은 새 확인이다.

   ```json
   {
     "reference": "<Gate 2 comment URL>",
     "log_commit": "<full private log commit SHA>",
     "digests": {
       "plan_sha256": "<approved plan digest>",
       "execution_input_sha256": "<approved unsigned input digest>",
       "copies_sha256": "<approved copy list digest>"
     },
     "confirmation": {
       "round": "<same round>",
       "checked_at_utc": "<new UTC>",
       "pins": {"authority_ref": "<Gate 1 comment URL>", "confirmed": true, "pins": []}
     }
   }
   ```

   입력, 승인, 사본 목록, 실행 시간과 공간 검증을 통과하면 도구는 Gate 2 URL, log commit,
   세 digest와 현재 pin 확인을 `invalidated.json`에 함께 게시한다. 게시 순간부터 같은 plan과
   Gate 2 URL의 재사용을 차단한다. Directory 동기화를 마친 뒤에만 plan과 현재 pin을 비교한다.
   게시 전 검증에서 거부되면 plan과 승인 URL은 유효 범위 내에서 다시 사용할 수 있다.
   pin이 다르면 `pins_changed`로 중단한다. 일치하면 같은 호출에서만 실행을 계속한다.

   `started.json`은 실행 시작 기록이다. 도구가 Gate 2 확인으로 만든 `current.json`을
   executor가 삭제 직전마다 원본 pin과 대조한다. 기존 A8 normal 입력의 내부 `approval.gate`는
   `R`이다. Monthly Gate 2 comment가 이 회차의 승인 근거다. 사후 검증까지 같은 실행 예산을 쓴다.
   journal 완료 순서, 양쪽 target 부재와 retained/pin identity, 추가분과 최신본의 A1/A2,
   최신본 RPO 및 재관찰 일치를 확인한다. 실패하면 다음 단계로 진행하지 않는다.

5. **사본 정리와 종료**. 사후 검증 통과 뒤 같은 Gate 2의 사본 목록을 다시 대조해
   이전 회차의 승인된 dump만 정리한다. 대상은 `survey/captures`, `execution/verification`,
   `post`의 generation별 manifest가 지시하는 single-link regular dump다.
   Manifest, checksum, plan, journal, report와 이번 회차 사본은 보존한다.
   `verified`를 확인한 뒤 다음 정규 backup의 실제 성공을 확인하고
   `action: "close"`에 `{"reason":"next_backup_pass","confirmed":true}`를 전달한다.
   이 확인으로 다음 회차 정리 자격을 기록한다. 결과와 승인 comment를 private log에 남긴다.

### 중단과 상태 확인

출력이 유실되거나 exit가 0이 아니면 같은 회차에서 `action: "status"`, `details: {}`로 확인한다.
`next: refused_check_status`는 호출이 거부됐다는 뜻이다. `next: refused`는 executor 결과다.
`failure`는 짧은 분류만 표시한다. 출력에 운영 경로나 raw 오류를 복사하지 않는다.

- 회차 생성 전에는 검증된 전용 parent의 `.failures/`에서 시각과 회차로 private 기록을 찾는다.
  `pin_confirmation`, `expiry`, `schedule`, `previous_round`는 각각 현재 pin 확인, 만료 입력,
  실행 window, 앞선 미종료 회차를 확인한다. `attempt_exists`이면 기존 회차의 상태부터 확인한다.
  설정이나 실행 환경을 검증할 수 없거나 기록 공간이 부족하면 증거 기록도 실패할 수 있다.
- 조회가 시작됐다면 회차의 `failure.json`과 `survey/`를 확인한다.
  `deletion_limit`은 삭제 상한 초과, `no_candidates`는 후보 부재를 의미한다.
  승인 거부와 종료 거부는 `.failures/`의 phase 및 category를 확인한다.
- 실행 뒤에는 `started.json`, `result.json`, `execution/journal.jsonl`과 가능한 경우
  `refusal.json`, `post.json`, `cleanup.json`을 대조한다. `worker_unknown`이면 worker의 실제 종료부터
  확인한다. `started.json`이 생성된 회차에서는 어떤 결과에서도 다시 실행하지 않는다.

#### 실행 기록 게시가 중단됐을 때

월간 도구는 회차 안에서 `0600` 임시 파일에 기록하고 파일 동기화와 single-link 검사를 마친 뒤
원자적으로 최종 이름을 게시한다. 기존 이름이 있으면 중단한다. 게시 직후 directory를 동기화한다.
`.pending-*`는 미게시 자료다. 그대로 보존한다. 승인·상태 기록으로 읽거나 최종 이름으로 옮기지 않는다.

- `invalidated.json` 게시 전에 중단되어 `planned`이면 pin 비교 요청이 제출되지 않은 것으로 본다.
  Human이 현재 pin을 직접 다시 확인하고 새 확인 시각을 기록한다. 이전 확인 입력을 재전송하지 않는다.
  pin과 승인 범위가 그대로이고 plan이 유효할 때만 새 `confirmation`으로 다시 시도한다.
  pin이 바뀌었다면 실행을 중단하고 만료 후 일반 종료한다.
- `invalidated.json`이 보이고 실행 흔적이 없어 `expired`이면 plan을 폐기한다.
  게시 직후 동기화 실패, pin 불일치, `started.json` 게시 전 중단에도 Gate 2 URL은 이미 사용됐다.
  `never_started` 종료 후에도 이 URL을 다른 회차나 예외 종료에 다시 제출할 수 없다.
  아래 조회 중단 절차에 따라 worker 종료와 삭제 미시작을 확인하고 `never_started`로 종료한다.
  새 회차에서 다시 조회하고 새 Gate 2 승인을 받는다.
- 최종 `closed.json`이 없다면 직전 상태에서 요구하는 종료 근거를 다시 확인하고 `close`만 호출한다.
- Executor는 `started.json`과 `current.json`을 모두 게시하고 directory까지 동기화한 뒤에만 시작한다.
  `started.json`이 보이고 `result.json`이 없으면 `unknown`으로 취급한다.
  Worker가 종료됐는지 확인한 뒤 아래 예외 종료 절차를 따른다. 삭제 재실행은 금지한다.
- 이미 게시된 기록을 읽을 수 없거나 실행 결과와 승인 이력을 검증할 수 없으면
  `invalid_record` 또는 `approval_history`에서 중단한다. `comment_used`이면 기존 승인 역할을 대조한다.
  이전 버전의 `invalidated.json`에 pin 확인만 있으면 일치하는 `started.json`으로 승인 URL을 대조한다.
  URL을 확인할 수 없으면 새 승인을 받더라도 중단한다.
  손상된 기록은 그대로 보존해 별도로 조사한다. 기록 편집, 덮어쓰기, 승인 우회를 허용하지 않는다.

| 상태 | Human 조치 |
| --- | --- |
| `planned` | 승인 대기. 실행 시도가 중단됐다면 위 절차에 따라 현재 pin을 다시 확인한다 |
| `survey_failed`, `expired` | 아래 조회 중단 절차에 따라 worker 종료와 삭제 미시작을 확인하고 일반 종료한다 |
| `refused` | 아래 일반 종료의 증거를 모두 확인한다. 하나라도 불충분하면 예외 종료를 적용한다 |
| `partial`, `unknown` | 삭제 일부 완료 또는 결과 불명이다. worker와 양쪽 inventory를 확인하고 예외 종료를 적용한다 |
| `post_failed` | 사후 검증이 완료되지 않았다. 실제 보존·삭제 결과와 최신 backup 상태를 확인하고 예외 종료를 적용한다 |
| `cleanup_incomplete` | 정리 도중 중단됐다. 이전 회차별 잔여 dump를 확인해 기록하고 예외 종료를 적용한다 |
| `verified`, `closed` | 다음 정규 backup 성공을 확인해 앞 절의 종료를 기록하거나, 이미 기록한 종료 사유를 확인한다 |

#### 조회 도중 중단된 회차

1. Human이 조회 worker가 종료됐고 삭제 실행에 진입하지 않았음을 직접 확인한다.
   회차 폴더만 생겼거나 `summary.json` 작성을 마치지 못해도 같은 절차를 적용한다.
   `started.json` 또는 `execution`이 있거나 실행 여부가 불명확하면 예외 종료 절차를 따른다.
2. 두 사실을 모두 확인한 경우에만 `action: "close"`에
   `details: {"reason":"never_started","confirmed":true}`를 전달한다. `closed`를 확인하고 새 이름으로 조회한다.
3. `request.json`이 없거나 비어 있는 manifest 등으로 사본 전체를 식별할 수 없으면
   해당 회차의 dump를 모두 보존한다. `closed.json`의 `copies: null`은 자동 정리 제외를 뜻한다.
   이미 일반 종료된 회차도 `request.json`이 없으면 다음 정리 목록에서 제외한다.
   남아 있는 manifest나 dump를 직접 수정하거나 삭제하지 않는다.

#### 삭제 미전송을 입증한 거부의 일반 종료

Human이 worker 정상 종료, executor 결과 1과 삭제 미전송을 확인하고 `close`의
`details`로 `{"reason":"no_delete","confirmed":true}`를 전달한다.
도구는 supervisor가 종료와 결과를 확인한 기록, worker가 반환 직전에 쓴 회차별 증거,
실행 승인과 journal을 대조한다. 다음 두 경우만 일반 종료를 허용한다.

- Journal 생성 전 거부(`preflight`). Worker가 실행 전후에 attempt directory가 없음을 관찰했고
  종료 뒤에도 같은 사실을 확인한다. 기존 journal이 사라졌거나 빈 directory만 남으면 예외 종료가 필요하다.
- 첫 삭제 전 거부(`pre_delete`). 원본 plan과 Gate 2에 결속된 start, 삭제 완료 0건의 정상적인
  거부 finish가 있어야 한다. 중간에는 첫 요청의 intent와 그 요청에 대응하는 `not_sent` 쌍만 허용한다.

`refusal.json` 게시 후 directory 동기화에 실패하면 파일이 보여도 `refusal_unverified`로 처리한다.
증거 누락, 불일치, 읽기 실패, 손상(`refusal_unverified`) 또는 worker 종료 불명은 예외 종료로
넘긴다. 이전 도구에서 남긴 `refused`에도 같은 기준을 적용한다. 일반 종료한 회차의 검증 사본은
다음 회차의 정확한 승인 목록에 포함할 수 있다.

#### 예외 종료

사후 검증 worker의 임시 검증 자료는 현재 회차 안에 둔다. 강제 종료 뒤 남은 임시 directory와
사본, journal을 유지한다. `post_failed` 또는 `unknown`의 확인 절차와 승인을 마친 뒤 새 이름으로 조회한다.
이 자료를 지워서 다음 조회를 준비할 필요는 없다.

1. Human이 worker의 실제 종료를 확인한다. Private journal, local, R2의 현재 상태를 각각 대조해
   보낸 요청, 확인된 결과, 불확실한 항목과 남은 사본을 private log에 남긴다.
   일치 여부를 확인하기 어려우면 중단한다. 자동 재시도, state 편집, 삭제 재개를 금지한다.
2. Human이 같은 구현 PR에 이번 회차의 예외 종료만 승인하는 별도 comment를 직접 게시한다.
   작성자와 대상 회차, 확인한 범위, 보존 및 새 조회에 한정된 결정을 직접 대조한다.
   공개 comment에는 운영 상세를 넣지 않는다. Gate 1과 Gate 2, 이전 예외 종료의 comment는 재사용할 수 없다.
3. `action: "close"`와 다음 `details`로 해당 결정을 한 번 기록한다.
   CLI는 offline에서 URL 형식과 재사용을 검사하며 확인 항목은 모두 Human의 직접 확인이 필요하다.

   ```json
   {
     "reason": "exceptional",
     "confirmed": true,
     "worker_stopped": true,
     "local_checked": true,
     "r2_checked": true,
     "reference": "<separate Human approval comment URL>"
   }
   ```

`closed.json`은 종료 결정과 시각을 보존한다. 예외 종료한 회차의 사본은 자동 정리에서 제외한다.
정리 도중 중단됐거나 정리 시작 뒤 결과를 잃었다면 이전 회차의 남은 대상도 `preserve`에 기록해
자동 정리에서 제외한다. 별도 Human 결정 전까지 사본과 기록을 그대로 유지한다.
모든 `close`는 종료만 기록한다. 새 이름으로 pin을 다시 확인하고 새로 조회해 plan을 생성한다.
추가 삭제에는 새 log commit과 새 Gate 2 comment가 필요하다. 예외 종료 comment로 삭제를 승인할 수 없다.

미종료 회차가 있으면 새 조회를 차단한다. Recovery prefix 내부 불일치도 중단 사유다.
Dashboard와 수량 차이가 있으면 Human이 prefix 외부 여부와 집계 시점을 별도로 확인하고
결과만 기록한다. 약 7 GB에 도달하면 보존 정책 검토 근거를 남기고 다음 청구 기간 예상 비용이
USD 1을 넘으면 Human이 주기 변경을 검토한다. 자동 변경은 없다.

구현 검증은 `poetry run pytest tests/recovery/test_rotation_recurring.py`와
`./scripts/check.sh`를 사용한다. Linux 전용 supervisor case는 Linux CI에서 확인한다.
