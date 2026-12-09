{{- define "broker.image" -}}
{{- $repository := required "image.repository가 필요합니다" .Values.image.repository -}}
{{- $digest := required "image.digest가 필요합니다" .Values.image.digest -}}
{{- if not (regexMatch "^sha256:[0-9a-f]{64}$" $digest) -}}
{{- fail "image.digest는 SHA-256 digest여야 합니다" -}}
{{- end -}}
{{- printf "%s@%s" $repository $digest -}}
{{- end -}}

{{- define "broker.selector" -}}
app.kubernetes.io/name: nori-ai-broker
app.kubernetes.io/instance: {{ .Release.Name }}
{{- end -}}

{{- define "broker.podSecurity" -}}
automountServiceAccountToken: false
{{- with .Values.image.pullSecret }}
imagePullSecrets:
  - name: {{ . | quote }}
{{- end }}
securityContext:
  runAsNonRoot: true
  runAsUser: 10001
  runAsGroup: 10001
  fsGroup: 10001
  seccompProfile:
    type: RuntimeDefault
{{- end -}}

{{- define "broker.containerSecurity" -}}
allowPrivilegeEscalation: false
readOnlyRootFilesystem: true
capabilities:
  drop: ["ALL"]
{{- end -}}

{{- define "broker.databaseEnv" -}}
{{- $database := .Values.database -}}
{{- $egress := .Values.modelEgress -}}
{{- if eq $database.profile "gateway" -}}
{{- if or (ne .Release.Namespace "tc") (ne $database.gatewaySecret "ai-gateway-config") -}}
{{- fail "운영 DB는 tc namespace의 ai-gateway-config Secret을 사용해야 합니다" -}}
{{- end -}}
{{- if or $database.appSecret $database.migratorSecret $egress.databaseSecret -}}
{{- fail "운영 DB와 전용 DSN Secret을 함께 지정할 수 없습니다" -}}
{{- end -}}
{{- $peer := $database.externalPeer | default dict -}}
{{- if or (ne $peer.cidr "192.168.0.150/32") (ne (int $peer.port) 15432) -}}
{{- fail "운영 DB 접속 경로는 192.168.0.150:15432여야 합니다" -}}
{{- end -}}
- name: NORI_BROKER_DATABASE_PROFILE
  value: gateway
{{- range $key := list "AI_GATEWAY_DB_USER" "AI_GATEWAY_DB_PASSWORD" }}
- name: {{ $key }}
  valueFrom:
    secretKeyRef:
      name: {{ $database.gatewaySecret | quote }}
      key: {{ $key }}
{{- end }}
{{- else if eq $database.profile "dedicated" -}}
{{- $peer := $database.externalPeer | default dict -}}
{{- if or $database.gatewaySecret (eq $peer.cidr "192.168.0.150/32") -}}
{{- fail "격리 DB 설정에 기존 Gateway DB의 Secret 또는 접속 경로를 지정할 수 없습니다" -}}
{{- end -}}
{{- if or (eq $database.appSecret $database.migratorSecret)
          (and $egress.enabled (or (eq $database.appSecret $egress.databaseSecret)
                                  (eq $database.migratorSecret $egress.databaseSecret))) -}}
{{- fail "격리 DB의 앱·마이그레이션·집행기 DSN Secret을 각각 지정해 주세요" -}}
{{- end -}}
- name: NORI_BROKER_DATABASE_URL_FILE
  value: /etc/nori-broker/database/database-url
{{- else -}}
{{- fail "database.profile은 dedicated 또는 gateway여야 합니다" -}}
{{- end -}}
{{- end -}}

{{- define "broker.databaseMount" -}}
{{- if eq .Values.database.profile "dedicated" -}}
- {name: database, mountPath: /etc/nori-broker/database, readOnly: true}
{{- end -}}
{{- end -}}

{{- define "broker.databaseVolume" -}}
{{- if eq .root.Values.database.profile "dedicated" -}}
- name: database
  secret:
    secretName: {{ required "격리 DB의 DSN Secret이 필요합니다" .secret | quote }}
    items:
      - {key: database-url, path: database-url}
{{- end -}}
{{- end -}}
