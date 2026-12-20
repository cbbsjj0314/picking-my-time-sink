# Trusted Mapping Promotion Execution Contract

**Status** · Production promotion completed (2026-12-20 KST). **Risk Level** · High. **Review Level** · Fresh-context (focused delta review). **Independent Review Status** · Passed. **Human Gate** · Required, Approved with conditions. **Pre-Gate Merge Allowed** · No. **Production execution** · Passed. **Post-commit verification** · Passed.

## Authority and scope

이 계약은 기존 Human identity 승인을 받은 CHZZK–Steam category 160개를 `chzzk_category_game_mapping`에 한 번 insert하는 절차를 정의한다. Mac 준비 단계는 계약과 private package 작성, disposable PostgreSQL 검증 및 WSL2 인계 준비까지였으며, WSL2 통합과 격리 검증은 별도 단계였다. Production 접속과 실행에는 아래 review 및 Human Gate와 별도 explicit execution handoff가 필요했다. 이 작업은 schema, runtime, API, Web, scheduler, tracked universe 및 `Combined` formula를 변경하지 않는다. 기준 문서는 [Agent Workflow Runbook](../runbook/agent-workflow.md), [Category-To-Game Mapping Contract](category-to-game-mapping-contract.md), [Combined Source View Readiness Contract](combined-source-view-readiness-contract.md), [Data Governance](../data-governance.md)다.

2026-10-14 Human 결정은 Cloud → WSL2 cutover와 새 host 정상 동작 검증 전 신규 mapping 관련 production mutation을 제한했다. Human은 현재 writer authority, 이 제한의 적용 여부, 적용 시 exact batch 예외를 명시해야 한다. 기존 candidate read-only smoke와 `Combined` view 적용 승인은 각각 해당 작업 범위에 한정된다. [Runtime authority contract](cloud-runtime-authority-and-off-host-recovery-boundary.md#temporary-operational-authority-exception), [operator evidence](https://github.com/cbbsjj0314/picking-my-time-sink/pull/198#issuecomment-6405189159), [candidate smoke approval](https://github.com/cbbsjj0314/picking-my-time-sink/pull/196#issuecomment-6025903323)

## Fresh-context review and Human Gate

**Package reference** · `PMTS-TMP-EXEC-04`. 검토·승인·실행된 계약은 [`df93c9b87763c3436d6100fd11c14ca35894e838`](https://github.com/cbbsjj0314/picking-my-time-sink/blob/df93c9b87763c3436d6100fd11c14ca35894e838/docs/decisions/trusted-mapping-promotion-execution-contract.md)이다. Private seal과 당시 실행 근거는 이 정확한 revision에 계속 연결된다. Private seal은 package reference와 해당 revision, 기존 승인 manifest, 승인 당시 overlap 근거, 일회성 promotion·recovery 절차, verification 코드 및 실행 parameter 규칙을 연결한다. Manifest 원본과 row-level approval provenance를 재사용한다. 실행 입력은 private seal과 실제 bytes를 대조하고 160개 고유 category, 157개 고유 target 및 필수 provenance를 확인한다. Identifier 정규화, 재분류, target 교체 및 subset 실행을 금지한다.

해당 revision의 focused Fresh-context review는 `Passed`였다. Human Gate는 승인된 execution window와 별도 explicit execution handoff 등 게시된 조건을 충족하는 일회성 exact-batch promotion만 승인했다. 당시 review 범위는 위 실행 revision과 package에 한정된다. [Fresh-context Review Evidence](https://github.com/cbbsjj0314/picking-my-time-sink/pull/202#issuecomment-7858268293), [Human Gate](https://github.com/cbbsjj0314/picking-my-time-sink/pull/202#issuecomment-7868668544)

Fresh-context review와 Human Gate는 같은 package reference와 contract revision을 지목하고 private seal을 각각 확인한다. Human Gate에서 확정되는 실행 입력은 검토된 parameter 규칙에 따라 별도 private record로 기록하고 해당 bytes의 SHA-256을 승인 근거에 연결한다. 실행 시 independent review 및 Human Gate 기록의 reference, 실제 입력과 digest를 확인한다. Package bytes, contract revision 또는 parameter 규칙의 material change에는 새 package reference와 재검토 및 재승인이 필요하다. 검토된 규칙 내에서 이미 확정된 값이 바뀌면 해당 Human Gate 승인을 갱신한다. 변경으로 검토한 의미나 영향 범위가 달라지면 재검토도 필요하다.

| Human Gate 검토 항목 | 당시 결정 기준 |
| --- | --- |
| 운영 권한 | 2026-10-14 제한 해석 또는 exact batch 예외, authoritative writer/DB/schema/role, 실행 window, mapping writer 및 관련 DDL 작업 배제, explicit execution handoff |
| Batch와 제품 영향 | 기존에 확인된 batch 내부 및 pre-existing trusted mapping과의 many-to-one 관계, tracking 상태와 독립적인 identity 정책, `Combined` 영향 |
| Recovery | 승인 가능한 exact-batch 삭제 범위와 발동 조건. 실행 시 별도 승인된 recovery record로 receipt, 소유권 연속성, 후속 영향, writer 및 window를 확인한다. |

기존 [Human identity attestation](https://github.com/cbbsjj0314/picking-my-time-sink/pull/202#issuecomment-7615713050)의 `source_kind = 'human_identity_review'`, `reviewed_by = 'local_operator'`, `reviewed_at = 2026-12-11T09:13:21Z`를 유지한다. 새 실행 승인의 게시 시각으로 대체하지 않는다. `PMTS-TMP-EXEC-02`의 [독립 검토](https://github.com/cbbsjj0314/picking-my-time-sink/pull/202#issuecomment-7620539447)와 [만료된 실행 승인](https://github.com/cbbsjj0314/picking-my-time-sink/pull/202#issuecomment-7622177120)은 과거 근거로만 보존한다. `PMTS-TMP-EXEC-03`은 [독립 검토](https://github.com/cbbsjj0314/picking-my-time-sink/pull/202#issuecomment-7769031100)와 [조건부 승인](https://github.com/cbbsjj0314/picking-my-time-sink/pull/202#issuecomment-7771753861) 후 read-only baseline에서 중단했다. Promotion은 없었고 해당 Human Gate는 만료됐다.

Human은 runbook에 따라 같은 Draft PR에 Human Gate를 직접 comment 또는 review로 게시한다. Fresh-context review는 별도 read-only context에서 lock과 transaction, input binding, 검증 및 recovery evidence, privacy와 `Combined` 영향을 검토한다. Blocking finding을 해결하고 runbook의 human-authored evidence로 `Passed`를 확인한다. `PMTS-TMP-EXEC-04`의 focused Fresh-context review에는 transaction 초기화와 검증, seal, WSL2 격리 검증 근거 및 실행에 관여하는 모든 operator helper와 그 무결성 검사를 포함한다. 검토한 helper와 staging 및 실행에 쓰는 파일의 byte 일치를 독립적으로 확인한다. 이 batch의 실행에는 새 Human Gate와 별도 explicit execution handoff가 필요했으며, pre-gate merge는 허용되지 않았다. Public evidence는 package reference, 식별 가능한 contract revision, sanitized aggregate, 승인 범위와 최종 상태로 제한한다. Exact digest, private 경로, SQL, manifest, row-level provenance와 before/after image 및 receipt는 private으로 관리한다. 자격 증명은 package 및 receipt에 저장하지 않는다.

## Production execution result

2026-12-20 KST에 Human이 승인된 window 안에서 exact-batch promotion을 한 번 실행했다. 승인 category 160개와 canonical target 157개를 반영했고, 기존 trusted mapping을 보존했다. 최종 trusted mapping은 category 192개, target 187개였으며 production execution과 post-commit verification을 통과했다. Retry와 recovery는 수행하지 않았다. [Production Execution Evidence](https://github.com/cbbsjj0314/picking-my-time-sink/pull/202#issuecomment-7880609194)

이 사후 문서 갱신은 완료된 실행을 기록한다. 봉인된 execution package를 변경하거나 새 실행 권한을 부여하지 않는다. 향후 recovery 또는 추가 production mutation에는 별도의 Human 승인이 필요하다.

## Serving prerequisites

[PR #205 적용 근거](https://github.com/cbbsjj0314/picking-my-time-sink/pull/205#issuecomment-7667369036)의 [`024_srv_game_explore_period_metrics.sql`](https://github.com/cbbsjj0314/picking-my-time-sink/blob/93299c6987d45ecadc7275be684cbc8f61285f22/sql/postgres/024_srv_game_explore_period_metrics.sql)과 같은 revision의 `010_fact_steam_ccu_30m.sql`, `020_srv_game_latest_ccu.sql`을 private seal에 연결한다. 해당 적용은 mapping 실행 권한을 부여하지 않는다.

`024`의 게임별 `LIMIT 1`은 `srv_game_latest_ccu`가 게임당 최대 한 행을 반환한다는 전제에 의존한다. 쓰기 전과 별도 read-only 검증에서 대상 schema의 `020`·`024` 정의와 참조 대상, `020`의 게임별 `DISTINCT ON`과 최신 bucket 우선 정렬, `dim_game`·`tracked_game`의 게임 PK, `fact_steam_ccu_30m`의 `(canonical_game_id, bucket_time)` PK 및 아래 Steam identity 유일성을 확인한다. 전제가 다르면 중단한다. 기존 serving assertion과 statement 15초, lock 2초, idle transaction 20초, 전체 작업 90초 한도를 유지한다.

## Promotion procedure

Human은 기존 관리자 Unix socket으로 `postgres` 인증을 마친 뒤 지정된 private staging에서 절차를 실행한다. 실행 입력과 receipt는 인증 역할과 실제 실행 역할을 구분해 기록한다. 기존 runtime privilege 분리를 유지하며 Unix socket만 사용한다. Role·권한·membership 변경, 영구 PostgreSQL 설정 및 database·role 기본값 변경을 금지한다.

Operator preflight, promotion, commit 직후 검증, 불확실한 결과 판별, 별도 승인된 recovery와 그 검증은 모두 공통 `begin()`을 사용한다. 각 transaction에서 인증 역할을 확인하고 `SET LOCAL ROLE pmts_owner`로 전환해 effective role과 non-superuser 상태를 검증한다. 이어서 반드시 `SET LOCAL jit = off`를 적용하고 `SHOW jit`의 실제 결과가 `off`인지 확인한다. 이 설정은 해당 transaction에만 허용하며 operator가 선택할 수 없다. 설정 실패, 확인 누락 또는 불일치 시 즉시 중단한다. 이 절차를 마치기 전에 데이터 문장을 계획하거나 실행하지 않는다. 쓰기에서는 mapping table lock까지 snapshot을 만들지 않는 utility 명령만 사용한다. Read-only 경로에는 mapping 쓰기 lock을 추가하지 않는다. Operator는 실제 확인값을 session 근거에 남기고 승인 입력을 연결할 때 대조한다. 격리 검증에서 commit과 rollback 후 이전 session 값이 복원되는지 확인한다.

승인된 실행에서는 promotion 전에 operator가 기존 진단 기준과 동일한 deparse 조건으로 원래 `022` 정의를 대조하고 JIT가 꺼진 read-only baseline을 한 번 수행한다. 정의 차이, 15초 statement 한도 초과 또는 assertion 실패 시 promotion으로 진행하지 않는다. 정의 대조는 실행 환경의 drift 검사다. 가격 검증 추가와 serving 최적화는 범위 밖이다. 과거 진단에서 timeout은 재현되지 않았으며 마지막에 측정한 JIT OFF 결과만으로 개선 폭이나 운영 지연 상한을 확정할 수 없다.

1. **Current-state preflight.** 승인된 operator가 현재 authoritative writer와 role의 전체 행 가시성, live schema의 PK/FK/check, unique index, defaults, trigger/rule, RLS, serving view definition 및 writer 경로를 확인한다. Promotion과 recovery는 `REPEATABLE READ`에서 첫 데이터 snapshot 전에 `chzzk_category_game_mapping`의 `SHARE ROW EXCLUSIVE`를 `NOWAIT`로 얻는다. 승인된 Steam identity 행을 AppID 순서로 `FOR SHARE`, 참조된 `dim_game` 행을 canonical key 순서로 `FOR KEY SHARE`로 잠근다. `game_external_id`의 PK `(source, external_id)`와 non-null `(canonical_game_id, source)` partial unique index가 양방향 유일성을 보장한다. `FOR SHARE`는 canonical target 연결 변경을 포함한 해당 identity 행의 update/delete를 차단한다. `FOR KEY SHARE`는 canonical key 변경과 삭제를 막는다. 현재 tracked-universe writer는 Steam identity row를 먼저 잠근 후 `tracked_game`을 쓰므로 같은 identity → target 순서를 유지한다. 역순 변경이나 lock 경합은 짧은 lock timeout과 유한한 statement·idle·작업 시간 한도 안에서 전체 작업을 중단한다. [PostgreSQL LOCK](https://www.postgresql.org/docs/current/sql-lock.html)
2. **Eligibility and baseline.** 전체 mapping before-image를 확보한다. 승인 category key가 하나라도 존재하면 target이 같아도 중단한다. 모든 canonical target이 존재하고 승인 Steam AppID의 문자열이 현재 Steam identity와 정확히 일치해야 한다. Batch와 그 target에 연결된 기존 trusted category의 exact pair 집합을 승인 범위와 대조한다. 그 외 기존 행은 현재 baseline으로 보존한다. `tracked_game`은 같은 snapshot에서 읽고 category 및 distinct target 기준으로 active, inactive, not-tracked 분포를 각각 기록한다. Human이 제안 정책을 채택하면 tracking 상태 변화만으로 identity를 거부하지 않는다.
3. **Atomic insert and assertions.** Plain `INSERT` 한 번으로 `mapping_status = 'trusted'`와 Human이 확정한 provenance를 적용한다. `created_at` 및 `updated_at`에는 기존 기본값을 사용한다. `RETURNING`의 전체 행, table 전체의 exact union, `srv_chzzk_category_game_mapping`의 identity와 cardinality를 대조한다. 같은 snapshot에서 active tracked 대상과 trusted mapping을 조합한 예상 `srv_combined_game_activity_7d` membership, canonical grain 및 category count를 검증한다. `srv_combined_game_overview`의 현재 trusted 대표 category도 검증한다. Inactive 및 not-tracked target은 identity view에 포함되며 현재 active `Combined` activity universe에서는 제외된다. 기존 관측이 있으면 canonical game과 bucket 단위 activity가 즉시 달라질 수 있다. 대표 category도 현재 DB의 정렬 순서에 따라 달라질 수 있다. 관측 유무와 metric 값은 고정하지 않는다.
4. **Receipt and commit.** Commit 전에 package와 승인 입력, DB identity, transaction 식별자, 전체 before-image, 실제 insert 행, tracking 및 serving 검증을 연결한 private receipt를 durable storage에 저장한다. Lock, assertion, constraint, receipt 저장 실패 시 전체를 rollback한다. Commit 직후 같은 writer에서 새 read-only consistent snapshot으로 exact batch, 기존 행 보존, cardinality 및 serving을 다시 확인한다. Tracking과 관측은 새 snapshot 기준이다. 결과를 별도 private receipt로 남기고 검증이 끝날 때까지 다른 mapping 작업을 보류한다.
5. **Uncertain outcome.** Commit 응답 단절이나 post-commit 검증 실패 시 추가 쓰기를 중단한다. 승인된 read-only 절차로 원 transaction의 종료 상태와 receipt의 전체 before/after image를 현재 상태에 대조해 반영, 미반영 또는 미확정으로 기록한다. 부분 일치, 외부 변경 또는 소유권 불명확은 operator와 Human이 조사한다. 미반영으로 확인돼도 새 실행에는 현행 승인 범위 확인과 처음부터의 preflight가 필요하다.

## Exact-batch recovery

Commit 전에는 transaction rollback으로 종료한다. Commit 후에는 Human이 승인한 recovery record와 원본 promotion receipt가 있어야 한다. 같은 writer와 lock 순서에서 receipt의 exact keys와 전체 inserted row 및 row version을 확인하고, 운영 근거로 batch 소유권 연속성, 후속 변경 부재 및 recovery 영향을 확인한다. 누락, 변경, 동일 값 재삽입 의심 또는 확인되지 않은 영향이 있으면 중단한다.

해당 160개 행만 `DELETE RETURNING`으로 삭제한다. 전체 반환 행과 승인 receipt가 일치하고, 현재 non-batch before-image가 그대로 보존되며 identity와 `Combined` assertion을 만족해야 commit할 수 있다. Commit 전 private receipt를 보존하고 commit 뒤 별도 read-only snapshot에서 batch 부재 및 나머지 행 보존을 다시 확인한다. 실패하거나 결과가 불확실하면 promotion과 같은 read-only 판별 절차를 사용한다. 넓은 predicate 삭제, partial commit, 자동 재시도 및 full DB restore는 이 절차 범위 밖이다.
