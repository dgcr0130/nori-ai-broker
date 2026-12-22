# nori-ai-broker

독립 PostgreSQL을 사용하는 온프레미스 AI 브로커입니다. API는 질문 접수, Job 조회·취소, 대화 생성·목록·상세·삭제 및 저장 이벤트 SSE를 제공합니다. Worker는 PostgreSQL의 Job 정원·임대와 확정 단계를 읽고 LangGraph를 통해 전용 집행기에 모델 호출을 요청합니다. 2단계는 모델 전송과 단계 확정을 검증합니다. 현재 업무 그래프가 연결되지 않은 공개 질문은 모델 단계 이후 `PLAN_INVALID`로 종결합니다. 활성 운영 revision이 없으면 새 질문은 503 `INFERENCE_UNAVAILABLE`을 반환합니다.

## Windows 로컬 실행과 시험

Python 3.12, Docker Desktop의 Linux 엔진과 Docker Compose가 필요합니다. 저장소 루트에서 실행합니다. 비어 있는 경로와 고유한 Compose 프로젝트 이름을 지정하면 각 검증 실행이 별도 PostgreSQL 볼륨을 사용합니다.

```powershell
python -m venv .venv
$python = '.\.venv\Scripts\python.exe'
& $python -m pip install -r requirements.lock
& $python -m pip install --no-deps -e .

$project = 'nori-broker-phase2-local'
$env:NORI_BROKER_IMAGE = "nori-ai-broker:$project"
$env:NORI_BROKER_LOCAL_CONFIG_DIR = Join-Path (Get-Location) ".local/$project"
$local = $env:NORI_BROKER_LOCAL_CONFIG_DIR
if (Test-Path -LiteralPath $local) { throw '새 로컬 경로와 프로젝트 이름을 지정해 주세요' }
$registration = Join-Path $local 'registration'
[IO.Directory]::CreateDirectory($registration) | Out-Null
$utf8 = [Text.UTF8Encoding]::new($false)
$rng = [Security.Cryptography.RandomNumberGenerator]::Create()
function New-BrokerLocalKey {
    $bytes = [byte[]]::new(32)
    $rng.GetBytes($bytes)
    [Convert]::ToBase64String($bytes).TrimEnd('=').Replace('+','-').Replace('/','_')
}

foreach ($name in @('postgres', 'app', 'migrator')) {
    $value = New-BrokerLocalKey
    [IO.File]::WriteAllText((Join-Path $local "$name-password"), $value, $utf8)
    if ($name -ne 'postgres') {
        $dsn = "host=postgres port=5432 dbname=nori_ai_broker user=nori_broker_$name password=$value"
        [IO.File]::WriteAllText((Join-Path $local "$name-dsn"), $dsn, $utf8)
    }
}
[IO.File]::WriteAllText((Join-Path $local 'cursor-key'), (New-BrokerLocalKey), $utf8)
[IO.File]::WriteAllText((Join-Path $local 'model-egress-password'), (New-BrokerLocalKey), $utf8)
$rng.Dispose()
[IO.File]::WriteAllText((Join-Path $registration 'registration.json'), '{"queueLimit":10,"systems":{}}', $utf8)

docker compose -p $project config --quiet
docker compose -p $project up -d --wait --wait-timeout 120 postgres
docker compose -p $project cp (Join-Path $local 'model-egress-password') postgres:/tmp/model-egress-password
docker compose -p $project exec -T -e NORI_BROKER_EGRESS_PASSWORD_FILE=/tmp/model-egress-password postgres sh /docker-entrypoint-initdb.d/20-model-egress.sh
docker compose -p $project exec -T postgres rm -f /tmp/model-egress-password
$port = ((docker compose -p $project port postgres 5432) -split ':')[-1]
$pwApp = [IO.File]::ReadAllText((Join-Path $local 'app-password'))
$pwMigrator = [IO.File]::ReadAllText((Join-Path $local 'migrator-password'))
$pwEgress = [IO.File]::ReadAllText((Join-Path $local 'model-egress-password'))
$env:NORI_BROKER_TEST_APP_DSN = "host=127.0.0.1 port=$port dbname=nori_ai_broker user=nori_broker_app password=$pwApp"
$env:NORI_BROKER_TEST_MIGRATOR_DSN = "host=127.0.0.1 port=$port dbname=nori_ai_broker user=nori_broker_migrator password=$pwMigrator"
$env:NORI_BROKER_TEST_EGRESS_DSN = "host=127.0.0.1 port=$port dbname=nori_ai_broker user=nori_broker_egress password=$pwEgress"
$env:NORI_BROKER_DATABASE_URL = $env:NORI_BROKER_TEST_MIGRATOR_DSN
& $python -m alembic upgrade head
Remove-Item Env:NORI_BROKER_DATABASE_URL

& $python -m pytest --tb=short
```

시험은 지정 DB의 브로커 자료를 지웁니다. 위에서 만든 격리 시험 DB에만 시험 DSN을 설정하세요. 통합 시험은 세 역할의 DSN을 사용해 실제 PostgreSQL·HTTP·SSE와 루프백의 독립 TLS 모델 수신기를 실행합니다. 인증 시험은 임시 키를 생성합니다. Windows에서 한글 시험 출력을 UTF-8로 보려면 $env:PYTHONUTF8을 '1'로 설정합니다.

```powershell
docker build -t $env:NORI_BROKER_IMAGE .
docker compose -p $project up -d --no-build --wait --wait-timeout 120 api worker
docker compose -p $project ps -a
docker compose -p $project exec -T api python -c "from urllib.request import urlopen; print(urlopen('http://127.0.0.1:8000/health/ready').status)"
docker compose -p $project exec -T worker python -m nori_ai_broker.worker --probe ready
docker compose -p $project down --volumes
Remove-Item Env:NORI_BROKER_TEST_APP_DSN,Env:NORI_BROKER_TEST_MIGRATOR_DSN,Env:NORI_BROKER_TEST_EGRESS_DSN
```

API·Worker·Migrator는 내부 Compose 네트워크를 공유합니다. 로컬 통합 시험은 PostgreSQL에만 연결된 시험 망의 호스트 루프백 포트를 사용합니다. Compose API는 컨테이너 내부에서 점검합니다. 종료 뒤 해당 실행에서 생성한 .local 아래의 설정 경로도 정리할 수 있습니다.

## 실행 설정

- DB 연결은 libpq DSN을 지정한 NORI_BROKER_DATABASE_URL_FILE 또는 NORI_BROKER_DATABASE_URL 중 하나를 사용합니다. API와 Worker는 `nori_broker_app`, Alembic과 운영 revision 관리 명령은 `nori_broker_migrator`, 모델 집행기는 `nori_broker_egress`를 사용합니다. 1단계 DB를 올리기 전에 DBA가 [20-model-egress.sh](deploy/postgres/20-model-egress.sh)를 실행해 독립 역할과 CONNECT 권한을 준비합니다. 초기화 스크립트는 모델 암호 파일을 공급할 때만 해당 역할의 로그인을 엽니다. 이미 2단계 스키마를 적용한 전용 DB에도 같은 스크립트로 권한을 부여할 수 있습니다. 기존 Job과 이벤트는 남으므로 롤백 과정에서 스키마를 내리지 않습니다.
- 업무 그래프를 사용하는 시스템은 등록 JSON의 해당 시스템에 `"workflowFile": "systems/tc.yaml"`처럼 의도 등록 파일을 지정합니다. Compose 또는 Kubernetes의 등록 볼륨에서 이 경로는 등록 JSON 위치를 기준으로 하며, 같은 revision의 API와 Worker에 같은 파일을 제공합니다. [TC 등록](config/systems/tc.yaml)과 [Header 등록](config/systems/header.yaml)을 참조하세요. 업무 도구와 문서 구획의 스키마 및 필수 권한은 호스트의 계약에서 가져옵니다.
- NORI_BROKER_REGISTRATION_FILE은 JSON 파일 경로입니다. 최상위 키는 `queueLimit`과 `systems`입니다. `systems`의 각 시스템에는 `revision`, `issuer`, `serviceTokenSha256File`, `actorJwksFile`, `queueLimit`, `admissionEnabled`가 필요합니다. 자격 파일 경로는 절대 경로 또는 등록 파일 기준 상대 경로입니다. 서비스 토큰 SHA-256과 공개 JWKS를 사용합니다. 시스템 설정이나 워크플로 파일을 변경할 때는 해당 시스템에 새 `revision`을 지정합니다.
- NORI_BROKER_CURSOR_KEY_FILE은 대화 커서 서명에 쓰는 최소 32바이트의 Base64URL 키 파일입니다. 같은 배치의 API 인스턴스는 같은 키를 사용합니다. Worker는 /tmp에 상태 확인용 파일을 두며 NORI_BROKER_WORKER_HEALTH_DIR로 경로를 지정할 수 있습니다.

## protocol1 호스트 등록

- [격리 TC·헤더 호스트 등록 예제](examples/registrations/phase3-hosts.json)의 `host`는 선택 항목입니다. `queryUrl`과 `accessDecisionUrl`은 호스트의 내부 POST 주소이며, `contractUrl`은 계약을 조회하는 내부 GET 주소입니다. 세 경로는 같은 브로커 전용 Bearer 파일을 사용합니다. `credentialRef`는 운영 철회 식별자입니다.
- `contractDigest`에는 호스트 계약의 `contractDigest`를 적습니다. API와 Worker는 시작할 때 계약 지문과 워크플로를 검증하고, 검증에 실패한 시스템의 계약을 30초마다 다시 조회합니다. 검증이 끝날 때까지 해당 시스템의 접수와 실행을 닫습니다.
- 헤더, 요청과 응답의 바인딩, 실제 송신 입력 SHA-256, 실행 시도와 기한을 확인합니다. 접수 권한은 위임으로 제한하고 새 결과 열람은 현재 요청에서 검증한 actor를 사용합니다. 브로커는 호스트 위임 HMAC 키를 받지 않습니다.
- PostgreSQL 격리 시험에서 `python -m pytest tests/integration/test_host_protocol1.py tests/integration/test_access_decisions.py`를 실행합니다. JVM 호스트 왕복은 공통 스타터의 `AiPairedCancellationTest`가 실제 Java를 띄워 같은 브로커 시험을 호출합니다.

## 문서 원천과 색인 운영

시스템 등록 JSON에 각 문서 구획의 버킷·prefix·호스트 승인 도구를 명시합니다. TC에는 기존 권한 계약을 그대로 사용합니다.

```json
"documentSources": [
  {"bucket":"nori-tc","prefix":"00.rag/user/","tool":"document.user","resource":"user"},
  {"bucket":"nori-tc","prefix":"00.rag/admin/","tool":"document.admin","resource":"admin"}
]
```

`document.user`의 호스트 계약에는 `AI_DOC_READ`, `document.admin`에는 `AI_DOC_READ`와 `AI_ADMIN_DOC_READ`를 등록합니다. 다른 시스템의 버킷·prefix·권한은 각 호스트 계약을 사용합니다. 시스템별로 원천을 등록하며, 같은 버킷 안에서 겹치는 prefix는 등록할 수 없습니다. DB 마이그레이션 후 접근 제어와 `query_embedding`, `ingest_embedding` 두 모델 역할이 포함된 운영 revision을 등록합니다.

- 파일 원천은 `--file-root` 아래의 `<bucket>/<objectKey>`를 읽고 SHA-256을 원천 판본으로 사용합니다. S3 원천은 HTTPS `--s3-endpoint`와 읽기 자격을 사용합니다. `--s3-credential-file`에서는 `aws_access_key_id`와 `aws_secret_access_key`를, `--s3-credential-directory`에서는 Secret에 투영된 `access-key`와 `secret-key`를 읽습니다. 사설 인증서 체인은 `--s3-ca-file`에 지정합니다.
- S3의 기본 모드는 `--source-version`으로 지정한 불변 VersionId를 읽습니다. 기존 TC의 `null` 객체는 `--s3-unversioned`로 지정합니다. `inspect`가 반환하는 `sourceVersion`은 `sha256:<원본 해시>`입니다. 승인 후 같은 SHA-256으로 `stage`를 실행하면 검사 이후 바이트가 달라진 자료를 거부합니다.
- 승인 담당자는 원본과 `rag-meta`의 실제 적용 판본·참조 위치, 직렬화·마스킹 후 근거의 의미 보존, 등록 구획을 비교합니다. `inspect`는 그 검사 대상의 해시와 원천 위치가 결속된 검사 JSON을 출력합니다. 확인한 검사본으로만 `stage --inspection`을 실행합니다.
- 문서의 최신 후보를 반입하는 동안 기존 공식 판본은 계속 사용할 수 있습니다. 공식 폐기나 구획 이동이 확인되면 `revoke` 또는 `stage --retire-key <기존 객체 키>`로 이전 자료를 먼저 차단합니다. 대체 판본 검사가 실패해도 폐기한 자료는 차단 상태를 유지합니다.
- 워커는 PostgreSQL에 저장한 적재 배치를 기존 전용 송신 경계와 물리 그룹 정원으로 보냅니다. `status`의 승인·게시 시각, 남은 임베딩 입력 수, 제외 자료의 원본 줄과 사유로 확인합니다. 운영 관리 명령은 운영 프로필의 Gateway DB 로그인으로, 격리 환경은 migration DB 역할로 실행합니다.

```powershell
python -m nori_ai_broker.knowledge.cli inspect --system TC --bucket nori-tc --key 00.rag/user/example.md --source-version <SHA256> --file-root <ROOT>
python -m nori_ai_broker.knowledge.cli stage --system TC --bucket nori-tc --key 00.rag/user/example.md --source-version <SHA256> --file-root <ROOT> --inspection <APPROVED-JSON>
python -m nori_ai_broker.knowledge.cli status --system TC
python -m nori_ai_broker.knowledge.cli revoke --system TC --bucket nori-tc --key 00.rag/user/example.md
```

TC 차트의 `documentSource`는 내부 HTTPS 호스트 `nori-ai-broker-rag.nori.local`에서 사용자·관리자 구획의 GET·HEAD만 기존 SeaweedFS S3 서비스로 전달합니다. 운영 관리 환경에서는 해당 호스트가 내부 HTTPS Gateway로 해석되게 하고 기존 사설 CA를 신뢰합니다. 객체 반입 명령은 다음과 같습니다.

```powershell
python -m nori_ai_broker.knowledge.cli inspect --system TC --bucket nori-tc --key 00.rag/user/example.md --s3-endpoint https://nori-ai-broker-rag.nori.local:443 --s3-unversioned --s3-credential-directory <S3-CREDENTIALS> --s3-ca-file <CA-PEM>
python -m nori_ai_broker.knowledge.cli stage --system TC --bucket nori-tc --key 00.rag/user/example.md --s3-endpoint https://nori-ai-broker-rag.nori.local:443 --s3-unversioned --s3-credential-directory <S3-CREDENTIALS> --s3-ca-file <CA-PEM> --source-version sha256:<INSPECTED-HASH> --inspection <APPROVED-JSON>
```

임베딩 공간을 바꿀 때는 새 엔드포인트·서버 풀·물리 그룹을 사용할 경우 먼저 기존 질의·적재 프로필을 유지하는 운영 revision에 해당 자원을 등록합니다. 새 임베딩 프로필 revision을 등록하고 각 대상 시스템에 대해 `python -m nori_ai_broker.knowledge.cli reindex --system TC --runtime-revision <REVISION>`을 실행합니다. 새 공간의 전량 배치가 준비되면 활성 색인과 질의 프로필을 한 트랜잭션에서 바꿉니다. 적재 실패 시 기존 유효 색인에 대한 질의를 계속 처리하며 공식 폐기와 권한 변경은 즉시 적용합니다.

## Helm 렌더링

차트는 공통 이미지 digest를 사용합니다. API와 Worker의 replica 수는 각각 지정합니다. DB Secret의 파일 키는 database-url이며 API 자격 Secret에는 cursor-key와 등록 파일이 참조하는 파일을 둡니다. 등록 ConfigMap 키는 registration.json입니다. DB egress는 기본적으로 지정 namespace의 `app.kubernetes.io/name=nori-ai-broker-postgres` PostgreSQL Pod와 TCP 5432에 연결합니다. `database.externalPeer`를 지정한 환경은 해당 단일 IPv4 CIDR과 TCP 포트로 연결합니다. 두 환경 모두 클러스터 DNS를 허용합니다. API ingress를 쓰는 호스트 Pod에는 nori.io/ai-broker-client=true 레이블을 둡니다. NetworkPolicy를 집행할 CNI가 필요합니다. Migration Job이 스키마를 준비하면 API와 Worker가 Ready로 전환합니다.

```powershell
$chart = 'deploy/helm/nori-ai-broker'
$digest = docker image inspect $env:NORI_BROKER_IMAGE --format '{{.Id}}'
$values = @(
    '--set', 'image.repository=nori-ai-broker',
    '--set', "image.digest=$digest",
    '--set', 'api.replicas=2',
    '--set', 'worker.replicas=3',
    '--set', 'api.registrationConfigMap=broker-registration',
    '--set', 'api.credentialsSecret=broker-api-credentials',
    '--set', 'api.hostNamespace=broker-test-host',
    '--set', 'database.namespace=broker-test-data',
    '--set', 'database.appSecret=broker-app-dsn',
    '--set', 'database.migratorSecret=broker-migrator-dsn'
)
helm lint $chart @values
helm template broker $chart @values
```

렌더링의 로컬 digest는 설치 시 레지스트리에서 참조할 수 있는 이미지 digest로 지정합니다. 호스트 연결을 활성화할 때는 `hostConnections.enabled=true`, `hostConnections.credentialsSecret`과 `hostConnections.targets`에 승인된 이름·namespace·TCP 포트를 지정합니다. Worker와 API가 읽을 등록의 키 참조는 등록 ConfigMap 또는 `/etc/nori-broker/host`에 둡니다.

## GitLab 배포

`main` 파이프라인은 PostgreSQL 16 통합 시험과 Helm 렌더링을 통과한 커밋의 이미지를 Harbor에 올립니다. Trivy는 Kaniko가 반환한 digest에서 수정 가능한 `HIGH`와 `CRITICAL` 취약점을 검사합니다. 보호된 `main`에서 검사를 통과하면 `nori-ai-broker` 환경의 수동 배포를 실행할 수 있습니다.

- `HARBOR_CA_CERT` File 변수는 Trivy가 Harbor 사설 CA를 신뢰하는 데 사용합니다. `norisystem/nori-tc` 그룹에 상속된 변수를 사용합니다.
- 보호된 `nori-ai-broker` 환경 범위의 `BROKER_APPROVED_KUBE_SYSTEM_UID`에 승인된 클러스터의 `kube-system` namespace UID를 지정합니다.
- 러너의 클러스터 연결을 사용합니다. 별도 연결에는 File 변수 `KUBECONFIG`와 필요시 `BROKER_KUBE_CONTEXT`를 지정할 수 있습니다. 대상 namespace 기본값은 `BROKER_NAMESPACE=tc`입니다.
- [TC 기본 값](deploy/helm/nori-ai-broker/values-tc.yaml)은 `gateway` DB 프로필과 `192.168.0.150:15432/nori_ai_gateway`를 선택합니다. `tc/ai-gateway-config`의 두 로그인 키를 직접 읽어 `broker` 스키마를 사용합니다. 격리 배치의 `dedicated` 프로필은 별도 DB와 역할별 DSN을 사용합니다. 보호된 환경의 선택적 `BROKER_HELM_VALUES` File 변수를 그 위에 적용합니다. 승인된 `modelEgress.networkTargets`에 모델·독립 수신 제어 CIDR과 TCP 포트를, 필요한 경우 호스트 연결을 지정합니다. GitLab은 승인된 모델 대상이 있어야 배포합니다.
- 집행기는 GitLab 배포 시 활성화합니다. 기본 이미지 pull Secret은 `harbor-pull-secret`이며 `BROKER_IMAGE_PULL_SECRET`으로 바꿀 수 있습니다. [Helm 시험 값](deploy/ci/helm-values.yaml)은 격리 렌더링에 사용합니다.

표준 리소스와 파일 키는 다음과 같습니다. ConfigMap과 Secret은 브로커 Pod와 동일한 namespace에 둡니다. DB를 별도 namespace에 두는 경우에도 DB 연결 Secret은 브로커 namespace에 있습니다.

| 종류 | 이름 | 키 또는 내용 |
| --- | --- | --- |
| ConfigMap | `nori-ai-broker-registration` | `registration.json` 및 등록이 참조하는 상대 경로 파일 |
| Secret | `nori-ai-broker-api-credentials` | `cursor-key` 및 등록이 참조하는 자격 파일 |
| 기존 Secret | `ai-gateway-config` | `AI_GATEWAY_DB_USER`, `AI_GATEWAY_DB_PASSWORD`. TC 운영의 API·Worker·집행기·마이그레이션·활성화에서 직접 참조 |
| Secret | `nori-ai-broker-worker-credentials` | `worker-token`, Worker와 집행기 사이의 송신 승인 자격 |
| Secret | `nori-ai-broker-model-credentials` | 모델·수신 제어 자격, 아래의 파일명 계약 참조 |
| Secret | `nori-ai-broker-runtime` | `runtime.json`, `evidence.json`, 운영 활성화 요청 시 사용 |
| Secret | `nori-ai-broker-host-credentials` | 등록이 참조하는 호스트 자격 파일, 호스트 연결을 켠 경우 사용 |

배포 잡은 승인된 클러스터 UID를 확인하고, 렌더링한 Secret·ConfigMap의 존재와 고정 파일 키를 확인합니다. 조회 결과에는 누락된 리소스·키 이름만 표시합니다. 모델과 호스트 자격 파일명은 등록에 따라 달라지므로 승인된 등록의 참조와 일치시켜야 합니다. 실제 DB DSN, 모델 자격, 운영 설정과 서명 증거는 Secret으로 공급합니다. 사전 확인을 통과하면 스캔된 digest로 Helm 릴리스를 갱신하고, 마이그레이션 Job 완료와 API·Worker·집행기 롤아웃 및 Ready Pod의 `imageID`를 확인합니다. Helm 롤백 후에도 DB 스키마는 유지됩니다.

## 모델 등록 및 장애 대사

집행기는 클러스터 내부에서 Worker와 통신합니다. 차트의 `modelEgress.enabled`를 명시적으로 켜고 모델 자격 Secret을 지정합니다. `dedicated` 프로필에서는 집행기 전용 DSN Secret도 지정합니다. Worker와 집행기에만 `worker-token` 파일을 공유합니다. 모델 자격 파일명은 `<credential>.<generation>`이며 수신 제어용 자격 파일명은 `control_credential` 값입니다. 모델과 제어 서버는 HTTPS를 사용합니다. 사이트 내부 CA가 필요하면 `modelEgress.caSecret`에 `ca.crt`를 둡니다. `modelEgress.networkTargets`에는 모델과 독립 제어 주소의 단일 IP CIDR 및 TCP 포트를 넣습니다. API와 Worker는 모델 망에 대한 직접 허용 규칙을 받지 않습니다.

운영 revision은 [RuntimeConfig](src/nori_ai_broker/model_contract.py)의 JSON 스키마를 따릅니다. 전체·시스템 실행/대기 한도, 시스템별 역할 후보, 모델 프로필, endpoint, 서버 풀, 물리 그룹 및 라우팅 관측 설정을 등록합니다. 물리 장치는 이름·주소·프로필 변경에도 동일한 `physical_identity`를 유지합니다. 모델측 제어자는 모델의 호출 ID별 수신과 실제 종료, 세대별 신원 차단, 입력 토큰 상한을 독립 시험으로 입증한 뒤 revision JSON 지문에 서명합니다. 각 그룹의 증거는 해당 제어자의 공개키로 검증합니다. 서버, 자격 또는 종료 증거가 준비되기 전에는 운영 revision을 활성화할 수 없습니다.

질문 분류의 지시문과 기능 목록은 이미지의 코드와 등록 파일에서 만들며 모든 질문에 같습니다. 모델 서버의 앞부분 재사용(vLLM `--enable-prefix-caching`)이 계산을 줄이도록 `classification` 프로필의 `prompt`는 빈 문자열로 둡니다. `instruction_tokens`에는 그 지시문을 등록 모델의 tokenizer로 잰 토큰 수 이상을 적습니다. 입력 상한은 이 값에 질문별 입력의 UTF-8 바이트 수와 `template_token_overhead`를 더해 확인합니다. 값을 적지 않으면 지시문도 바이트 수로 세므로 분류가 입력 상한을 넘습니다. 지시문이 바뀐 이미지를 배포할 때는 이미지와 운영 revision을 같은 작업에서 바꾸고, 되돌릴 때도 함께 되돌립니다. `instruction_tokens`를 적은 revision은 이 항목을 모르는 이전 이미지에서 읽지 못합니다.

Kubernetes에서는 승인된 설정과 증거를 `nori-ai-broker-runtime` Secret의 `runtime.json`, `evidence.json` 키에 둡니다. 보호된 배포 잡에 `BROKER_ACTIVATE_RUNTIME=true`를 지정하면 마이그레이션과 세 Deployment의 롤아웃을 확인한 뒤 별도 Job을 실행합니다. Job은 마이그레이션 DB 역할과 API와 동일한 등록 ConfigMap·참조 파일을 사용합니다. 등록 revision은 운영 설정과 일치해야 하며 대상 시스템의 `admissionEnabled`가 켜져 있어야 합니다. 모델 자격은 집행기에만 연결합니다.

활성화 Job이 실패하면 배포 잡도 실패로 종료되며 이미 완료된 Helm 릴리스는 유지됩니다. Helm 롤백 후에도 DB 활성 revision은 유지되므로 복구 시 DB의 활성 판본과 `runtime_change`를 확인해야 합니다. 문서 원천 또는 계약의 문서 구획 권한이 바뀌면 시스템 등록을 갱신한 뒤 기존에 서명된 `runtime.json`과 `evidence.json`으로 활성화 Job을 다시 실행합니다. 임베딩 공간 변경으로 등록이 `RAG_PREPARING`에 들어가면 기존 색인 전환 절차에서 활성 판본을 확인합니다.

로컬이나 운영 관리 환경의 실행 명령은 다음과 같습니다.

```powershell
& $python -m nori_ai_broker.runtime activate runtime.json evidence.json registration.json
& $python -m nori_ai_broker.runtime revoke credential <credential-reference>
```

등록 입력과 실패 이력은 브로커 DB의 `runtime_revision`과 `runtime_change`에서 확인합니다. 독립 철회는 같은 활성 revision의 새 요청과 기존 Job 양쪽에 적용합니다. 모델 자격의 비밀값은 집행기에 연결한 Secret에서 읽습니다.

수신 제어자는 vLLM 호환 요청의 `X-Nori-Group`, `X-Nori-Generation`, `X-Nori-Call`, `X-Nori-Attempt`, `X-Nori-Ownership`, `X-Nori-Digest`, `X-Nori-Deadline`을 검증합니다. 호출 시도마다 최초 한 번만 수락하고, 응답 본문 SHA-256과 실제 종료를 서명한 `X-Nori-Terminal`을 반환합니다. 증거는 키 정렬·공백 제거 UTF-8 JSON 본문과 Base64URL Ed25519 서명을 포함한 `body`, `signature` 객체입니다. HTTP 응답 헤더에는 해당 객체 전체를 Base64URL로 인코딩합니다. 토큰을 회전할 때 기존 세대 토큰은 수신측에서 새 연결, 기존 연결, 수신 대기 중 요청 모두에 차단됩니다.

보류 호출은 `model_call`의 `UNCERTAIN`과 미반환 `released_at`으로 조회합니다. DBA 및 수신 제어자가 다음 세대 자격을 준비한 뒤 해당 집행기 환경에서 `python -m nori_ai_broker.model_egress --fence <group-id>`를 실행합니다. 집행기는 `POST /nori-control/v1/groups/{group}/fence`의 세대 차단 증거와 `POST /nori-control/v1/groups/{group}/calls/{call}/{attempt}`의 호출별 종료 또는 미시작 증거를 검증합니다. 실제 종료가 보류 중이면 명령은 실패로 종료하며 재실행 시 이미 기록한 차단을 재사용합니다. `model_fence`에서 독립 차단 효력과 마지막 수락 가능 시각을, `model_call.receipt`에서 원격 수신 및 종료 증거를 확인합니다. 두 증거가 모두 기록되면 정원을 반환하고 새 세대를 엽니다.

`modelControl.enabled`를 켜고 대사할 `groups`와 수신 제어용 `controlSecret`, `controlKeys`를 지정하면 그룹별 CronJob이 1분마다 보류를 대사합니다. 수신한 호출의 유효한 종료 증거를 확인하면 정원을 반환합니다. 모든 보류를 수신기가 미수신으로 응답했고 가장 오래된 보류가 `fenceUnknownAfterSeconds`(기본 240초) 이상이면 다음 세대를 확인합니다. 현재 세대에서 종료 증거가 기록된 호출이 있고 그룹의 모든 endpoint에 다음 세대 송신 키가 준비되면 세대를 교체합니다. 중단된 차단은 다음 세대 키가 준비된 경우 다음 대사에서 재개합니다.

대사는 그룹, 세대, 남은 보류와 경보를 JSON 한 줄로 기록합니다. `alertAfterSeconds`(기본 360초)를 넘긴 보류, 제어 응답 오류, 종료 증거 거절, 다음 세대 키 누락, 현 세대 종료 증거 부재, 차단 미완료는 종료 코드 1과 CronJob 실패 이력에서 확인합니다.

OPS-3에 따라 수신기 `sender_generations`와 집행기 `modelEgress.senderKeys`에 3~8세대를 미리 준비합니다. 수신기 설정은 백업하고 ConfigMap을 갱신한 뒤 수신기를 재시작합니다. 기존 수신 원장을 계속 사용합니다. 집행기에 장착할 키 이름 목록은 CronJob의 `--sender-keys`에도 전달되며, CronJob은 수신 제어용 키만 장착합니다. 수신기와 집행기에 준비한 세대가 일치하는지 키 이름으로 대조합니다.

수신기의 허용 모델 이름(`operations`)은 원장 신원에 포함됩니다. 같은 서버에서 모델만 바꿀 때는 진행 중인 호출이 없는지 확인하고, 실행 중인 수신기에서 `python -m nori_ai_broker.model_receiver --replace-models <새 구성 JSON>`으로 기존 원장을 새 구성에 이은 다음 ConfigMap을 갱신하고 재시작합니다. 허용 모델 외의 항목이 다르거나 종료하지 않은 호출이 있으면 거부합니다. 되돌릴 때는 새 구성으로 실행 중인 수신기에서 이전 구성으로 같은 명령을 실행합니다.
