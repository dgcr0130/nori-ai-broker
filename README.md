# nori-ai-broker

독립 PostgreSQL을 사용하는 온프레미스 AI 브로커입니다. 1단계 API는 질문 접수, Job 조회·취소, 대화 생성·목록·상세·삭제 및 저장 이벤트 SSE를 제공합니다. Worker는 기한이 지난 Job을 정리하고 예약을 반환합니다. 답변과 실행 시작을 만드는 처리는 회귀 시험의 fixture에서 사용합니다.

## Windows 로컬 실행과 시험

Python 3.12, Docker Desktop의 Linux 엔진과 Docker Compose가 필요합니다. 저장소 루트에서 실행합니다. 비어 있는 경로와 고유한 Compose 프로젝트 이름을 지정하면 각 검증 실행이 별도 PostgreSQL 볼륨을 사용합니다.

```powershell
python -m venv .venv
$python = '.\.venv\Scripts\python.exe'
& $python -m pip install -r requirements.lock
& $python -m pip install --no-deps -e .

$project = 'nori-broker-phase1-local'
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
$rng.Dispose()
[IO.File]::WriteAllText((Join-Path $registration 'registration.json'), '{"revision":"local-empty","queueLimit":10,"systems":{}}', $utf8)

docker compose -p $project config --quiet
docker compose -p $project up -d --wait --wait-timeout 120 postgres
$port = ((docker compose -p $project port postgres 5432) -split ':')[-1]
$pwApp = [IO.File]::ReadAllText((Join-Path $local 'app-password'))
$pwMigrator = [IO.File]::ReadAllText((Join-Path $local 'migrator-password'))
$env:NORI_BROKER_TEST_APP_DSN = "host=127.0.0.1 port=$port dbname=nori_ai_broker user=nori_broker_app password=$pwApp"
$env:NORI_BROKER_TEST_MIGRATOR_DSN = "host=127.0.0.1 port=$port dbname=nori_ai_broker user=nori_broker_migrator password=$pwMigrator"
$env:NORI_BROKER_DATABASE_URL = $env:NORI_BROKER_TEST_MIGRATOR_DSN
& $python -m alembic upgrade head
Remove-Item Env:NORI_BROKER_DATABASE_URL

& $python -m pytest tests/unit/test_auth.py tests/integration/test_wire_v1.py tests/integration/test_admission_sse.py --tb=short
```

시험은 지정 DB의 브로커 자료를 지웁니다. 위에서 만든 격리 시험 DB에만 시험 DSN을 설정하세요. 통합 시험은 두 DSN이 설정된 환경에서 실제 PostgreSQL·HTTP·SSE를 사용합니다. 인증 시험은 임시 키를 생성합니다. Windows에서 한글 시험 출력을 UTF-8로 보려면 $env:PYTHONUTF8을 '1'로 설정합니다.

```powershell
docker build -t $env:NORI_BROKER_IMAGE .
docker compose -p $project up -d --no-build --wait --wait-timeout 120 api worker
docker compose -p $project ps -a
docker compose -p $project exec -T api python -c "from urllib.request import urlopen; print(urlopen('http://127.0.0.1:8000/health/ready').status)"
docker compose -p $project exec -T worker python -m nori_ai_broker.worker --probe ready
docker compose -p $project down --volumes
Remove-Item Env:NORI_BROKER_TEST_APP_DSN,Env:NORI_BROKER_TEST_MIGRATOR_DSN
```

API·Worker·Migrator는 내부 Compose 네트워크를 공유합니다. 로컬 통합 시험은 PostgreSQL에만 연결된 시험 망의 호스트 루프백 포트를 사용합니다. Compose API는 컨테이너 내부에서 점검합니다. 종료 뒤 해당 실행에서 생성한 .local 아래의 설정 경로도 정리할 수 있습니다.

## 실행 설정

- DB 연결은 libpq DSN을 지정한 NORI_BROKER_DATABASE_URL_FILE 또는 NORI_BROKER_DATABASE_URL 중 하나를 사용합니다. API와 Worker는 nori_ai_broker의 nori_broker_app을 사용하고 Alembic은 nori_broker_migrator를 사용합니다. 공동 PostgreSQL에 설치할 때 DBA가 브로커 전용 DB와 서로 멤버십이 없는 두 역할을 만들고, 브로커 역할의 다른 DB CONNECT 및 다른 스키마 권한을 차단합니다.
- NORI_BROKER_REGISTRATION_FILE은 JSON 파일 경로입니다. 최상위 키는 revision, queueLimit, systems입니다. systems의 키는 시스템 ID입니다. 값에는 issuer, serviceTokenSha256File, actorJwksFile, reviewPermission, queueLimit, admissionEnabled가 필요합니다. 자격 파일 경로는 절대 경로 또는 등록 파일 기준 상대 경로입니다. 서비스 토큰 SHA-256과 공개 JWKS를 사용합니다. 설정을 변경하면 새 revision으로 반영합니다.
- NORI_BROKER_CURSOR_KEY_FILE은 대화 커서 서명에 쓰는 최소 32바이트의 Base64URL 키 파일입니다. 같은 배치의 API 인스턴스는 같은 키를 사용합니다. Worker는 /tmp에 상태 확인용 파일을 두며 NORI_BROKER_WORKER_HEALTH_DIR로 경로를 지정할 수 있습니다.

## Helm 렌더링

차트는 공통 이미지 digest를 사용합니다. API와 Worker의 replica 수는 각각 지정합니다. DB Secret의 파일 키는 database-url이며 API 자격 Secret에는 cursor-key와 등록 파일이 참조하는 파일을 둡니다. 등록 ConfigMap 키는 registration.json입니다. 차트의 egress는 지정 namespace에서 app.kubernetes.io/name=nori-ai-broker-postgres를 가진 PostgreSQL Pod와 클러스터 DNS로 제한합니다. API ingress를 쓰는 호스트 Pod에는 nori.io/ai-broker-client=true 레이블을 둡니다. NetworkPolicy를 집행할 CNI가 필요합니다. Migration Job이 스키마를 준비하면 API와 Worker가 Ready로 전환합니다.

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

렌더링의 로컬 digest는 설치 시 레지스트리에서 참조할 수 있는 이미지 digest로 지정합니다.
