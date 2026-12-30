{{/*
Expand the name of the chart.
*/}}
{{- define "helm.name" -}}
{{- default .Chart.Name .Values.nameOverride | trunc 63 | trimSuffix "-" }}
{{- end }}

{{/*
Create a default fully qualified app name.
We truncate at 63 chars because some Kubernetes name fields are limited to this (by the DNS naming spec).
If release name contains chart name it will be used as a full name.
*/}}
{{- define "helm.fullname" -}}
{{- if .Values.fullnameOverride }}
{{- .Values.fullnameOverride | trunc 63 | trimSuffix "-" }}
{{- else }}
{{- $name := default .Chart.Name .Values.nameOverride }}
{{- if contains $name .Release.Name }}
{{- .Release.Name | trunc 63 | trimSuffix "-" }}
{{- else }}
{{- printf "%s-%s" .Release.Name $name | trunc 63 | trimSuffix "-" }}
{{- end }}
{{- end }}
{{- end }}

{{/*
Create chart name and version as used by the chart label.
*/}}
{{- define "helm.chart" -}}
{{- printf "%s-%s" .Chart.Name .Chart.Version | replace "+" "_" | trunc 63 | trimSuffix "-" }}
{{- end }}

{{/*
Common labels
*/}}
{{- define "helm.labels" -}}
helm.sh/chart: {{ include "helm.chart" . }}
{{ include "helm.selectorLabels" . }}
{{- if .Chart.AppVersion }}
app.kubernetes.io/version: {{ .Chart.AppVersion | quote }}
{{- end }}
app.kubernetes.io/managed-by: {{ .Release.Service }}
{{- end }}

{{/*
Selector labels
*/}}
{{- define "helm.selectorLabels" -}}
app.kubernetes.io/name: {{ include "helm.name" . }}
app.kubernetes.io/instance: {{ .Release.Name }}
{{- end }}

{{/*
LLM_SLOTS: llm.slots, else the running engine's parallel (empty with
engine none: core then uses 1). core uses it only when the server's /props
has no total_slots.
*/}}
{{- define "dcb.llmSlots" -}}
{{- if .Values.llm.slots }}
{{- include "dcb.number" .Values.llm.slots }}
{{- else if eq (include "dcb.llmEngine" .) "strata" }}
{{- include "dcb.number" .Values.strata.parallel }}
{{- else if eq (include "dcb.llmEngine" .) "llamacpp" }}
{{- include "dcb.number" .Values.llamacpp.parallel }}
{{- end }}
{{- end }}

{{/*
A value as the text of an env var. A number from a values file is a float64,
which prints in exponent form from 1000000 up ("1.5e+06"), and core refuses
that: a whole one is written in plain digits. Anything else stays as it is (a
string such as "4g", a fraction, a typo for core to refuse), and null is
empty. Usage: include "dcb.number" value
*/}}
{{- define "dcb.number" -}}
{{- if kindIs "float64" . }}
{{- if eq . (floor .) }}
{{- printf "%.0f" . }}
{{- else }}
{{- toString . }}
{{- end }}
{{- else if not (kindIs "invalid" .) }}
{{- toString . }}
{{- end }}
{{- end }}

{{/*
llamacpp.cacheRamMiB as llama.cpp's --cache-ram, or "" to leave its default.
Empty and null (an override that deletes the default) both mean unset; 0
(off) and -1 (no limit) are real values, so this is not a plain truthiness
test. Anything that is not a whole number fails the render.
*/}}
{{- define "dcb.cacheRamMiB" -}}
{{- $v := .Values.llamacpp.cacheRamMiB }}
{{- if kindIs "string" $v }}
{{- if $v }}
{{- if not (regexMatch "^-?[0-9]+$" $v) }}
{{- fail (printf "llamacpp.cacheRamMiB must be a whole number of MiB (0 = off, -1 = no limit), not %q" $v) }}
{{- end }}
{{- $v }}
{{- end }}
{{- else if or (kindIs "float64" $v) (kindIs "int" $v) (kindIs "int64" $v) }}
{{- if ne (float64 $v) (floor $v) }}
{{- fail (printf "llamacpp.cacheRamMiB must be a whole number of MiB, not %v" $v) }}
{{- end }}
{{- int64 $v }}
{{- else if not (kindIs "invalid" $v) }}
{{- fail (printf "llamacpp.cacheRamMiB must be a whole number of MiB, not %v" $v) }}
{{- end }}
{{- end }}

{{/*
With engine=strata, core's LLM_API_KEY is Strata's own key (core.yaml). A
role's or side job's own key with no host of its own would replace it for
that job (llm_roles prefers the job's key), and Strata refuses every other
key: say a persona.apiKey left over from a remote persona, and every chat
reply fails. So such a key fails the render. A side job with no host of
its own uses the brain's, so it is fine when brain.llmHost is set. The same holds for a server
outside the chart named by llm.host, but there the operator chose the key.
*/}}
{{- define "dcb.checkStrataKeys" -}}
{{- if eq (include "dcb.llmEngine" .) "strata" }}
{{- /* name: (the job, the host it falls back to: side jobs use the brain's) */}}
{{- $jobs := dict
  "persona" (list .Values.persona "")
  "brain" (list .Values.brain "")
  "research" (list .Values.research .Values.brain.llmHost)
  "diffusion.promptRewrite" (list .Values.diffusion.promptRewrite .Values.brain.llmHost)
  "diffusion.review" (list .Values.diffusion.review .Values.brain.llmHost)
}}
{{- range $name, $pair := $jobs }}
{{- $job := index $pair 0 }}
{{- if and $job.apiKey (not (or $job.llmHost (index $pair 1))) }}
{{- fail (printf "%s.apiKey is set but %s.llmHost is not: with llm.engine strata it would replace Strata's own key for %s, which Strata refuses. Set %s.llmHost to the server the key is for, or remove the key." $name $name $name $name) }}
{{- end }}
{{- end }}
{{- end }}
{{- end }}

{{/*
The local LLM server this release runs (llm.engine): llamacpp, strata, or
none (no local server; core uses llm.host, which must then be set). Anything
else fails the render rather than quietly running neither.
*/}}
{{- define "dcb.llmEngine" -}}
{{- $engine := .Values.llm.engine | default "llamacpp" }}
{{- if not (has $engine (list "llamacpp" "strata" "none")) }}
{{- fail (printf "llm.engine must be llamacpp, strata or none, not %q" $engine) }}
{{- end }}
{{- if and (eq $engine "none") (not .Values.llm.host) }}
{{- fail "llm.engine none runs no LLM server, so llm.host must name the one core uses" }}
{{- end }}
{{- $engine }}
{{- end }}

{{/*
"true" when this release runs its own diffusion pod: diffusion.enabled and no
diffusion.url. With a url, core uses that service (IMAGE_GEN_ENABLED still
follows diffusion.enabled) and the chart renders no pod, Service or volume.
*/}}
{{- define "dcb.diffusionPod" -}}
{{- if and .Values.diffusion.enabled (not .Values.diffusion.url) }}true{{ end }}
{{- end }}

{{/*
core's LLM_HOST: llm.host when set, else the in-cluster service of the
selected engine. An explicit llm.host is kept as-is, so it must be changed
too when switching engines.
*/}}
{{- define "dcb.llmHost" -}}
{{- if .Values.llm.host }}
{{- .Values.llm.host }}
{{- else if eq (include "dcb.llmEngine" .) "strata" }}
{{- printf "http://%s-strata-service.%s.svc.cluster.local:%v" .Release.Name .Release.Namespace .Values.strata.port }}
{{- else }}
{{- printf "http://%s-llamacpp-service.%s.svc.cluster.local:%v" .Release.Name .Release.Namespace .Values.llamacpp.port }}
{{- end }}
{{- end }}

{{/*
The Secret holding Strata's API key (key STRATA_API_KEY): read by the Strata
pod (API_KEY) and by core (LLM_API_KEY), so the two can never disagree. Strata
always runs with a key; without one of ours it would make its own, which
core would never see, so the render fails instead.
*/}}
{{- define "dcb.strataSecretName" -}}
{{- if .Values.strata.existingSecret }}
{{- .Values.strata.existingSecret }}
{{- else if .Values.strata.apiKey }}
{{- printf "%s-strata-secret" .Release.Name }}
{{- else }}
{{- fail "llm.engine=strata needs strata.apiKey or strata.existingSecret (key STRATA_API_KEY): Strata will not serve without an API key" }}
{{- end }}
{{- end }}

{{/*
A positive whole number, as digits; fails the render otherwise. For counts a
template multiplies: sprig's mul turns anything it cannot parse ("40k") into
0, which would quietly become llama.cpp's "use the model's own context".
Values numbers arrive as float64 (so 1000000 is 1e+06 as a string), hence the
numeric branch. Usage: include "dcb.wholeNumber" (list "key.path" value)
*/}}
{{- define "dcb.wholeNumber" -}}
{{- $name := index . 0 }}
{{- $v := index . 1 }}
{{- $ok := false }}
{{- if kindIs "string" $v }}
{{- $ok = regexMatch "^[1-9][0-9]*$" $v }}
{{- else if or (kindIs "float64" $v) (kindIs "int" $v) (kindIs "int64" $v) }}
{{- $ok = and (gt (float64 $v) 0.0) (eq (float64 $v) (floor $v)) }}
{{- end }}
{{- if not $ok }}
{{- fail (printf "%s must be a positive whole number, not %v" $name $v) }}
{{- end }}
{{- int64 $v }}
{{- end }}
{{/*
REDIS_HOST for core and the dashboard: redisHost when set, else this release's
own Redis service (templates/redis.yaml).
*/}}
{{- define "dcb.redisHost" -}}
{{- if .Values.redisHost }}
{{- .Values.redisHost | toString }}
{{- else }}
{{- printf "%s-redis-service.%s.svc.cluster.local" .Release.Name .Release.Namespace }}
{{- end }}
{{- end }}

{{/*
WORKSPACE_INSTANCE, for core and the dashboard: every stored setting and admin
key in Redis carries it, so the two must never differ. Namespace + release
name: the reaper only removes containers with its own label, so two same-named
releases in different namespaces must not share it.
*/}}
{{- define "dcb.workspaceInstance" -}}
{{- printf "%s-%s" .Release.Namespace .Release.Name }}
{{- end }}

{{/*
The Secret holding the Redis password (key REDIS_PASSWORD): read by the Redis
pod, core and the dashboard. Empty = no password.
*/}}
{{- define "dcb.redisSecretName" -}}
{{- if .Values.redis.existingSecret }}
{{- .Values.redis.existingSecret }}
{{- else if .Values.redis.password }}
{{- printf "%s-redis-secret" .Release.Name }}
{{- end }}
{{- end }}

{{/*
The Secret holding the login application's client secret (key
DASHBOARD_DISCORD_CLIENT_SECRET). Its own, not core's: the dashboard must not
reach the bot token.
*/}}
{{- define "dcb.dashboardSecretName" -}}
{{- .Values.dashboard.existingSecret | default (printf "%s-dashboard-secret" .Release.Name) }}
{{- end }}

{{/*
dashboard.trustedProxies as DASHBOARD_TRUSTED_PROXIES: a string, or a list
joined with commas. A /0 fails the render: it trusts every address, so every
visitor could choose their own, and the dashboard will not start with it.
So does an entry that is not an address or a network (the shape only: an IPv6
address is left to the dashboard to read in full).
*/}}
{{- define "dcb.trustedProxies" -}}
{{- $proxies := .Values.dashboard.trustedProxies | default "" }}
{{- if kindIs "slice" $proxies }}
{{- $proxies = join "," $proxies }}
{{- end }}
{{- range regexSplit "[,\\s]+" (toString $proxies) -1 }}
{{- if regexMatch "/(0+|0\\.0\\.0\\.0)$" . }}
{{- fail (printf "dashboard.trustedProxies: %q trusts every address, so visitors could choose their own: list only the proxies in front of the dashboard" .) }}
{{- end }}
{{- $octet := "(25[0-5]|2[0-4][0-9]|1[0-9][0-9]|[1-9]?[0-9])" }}
{{- $ipv4 := printf "(%s\\.){3}%s" $octet $octet }}
{{- $v4net := printf "%s(/(0*(3[0-2]|[12]?[0-9])|%s))?" $ipv4 $ipv4 }}
{{- $v6net := "[0-9a-fA-F.]*:[0-9a-fA-F.]*:[0-9a-fA-F:.]*(%[^/%]+)?(/0*(12[0-8]|1[01][0-9]|[1-9]?[0-9]))?" }}
{{- if and . (not (regexMatch (printf "^(%s|%s)$" $v4net $v6net) .)) }}
{{- fail (printf "dashboard.trustedProxies: %q is not a network like 10.0.0.0/8" .) }}
{{- end }}
{{- end }}
{{- $proxies }}
{{- end }}

{{/*
The dashboard pod's whole environment, listed one by one so it can never pick
up core's credentials. templates/dashboard.yaml also hashes it.
*/}}
{{- define "dcb.dashboardEnv" -}}
- name: REDIS_HOST
  value: {{ include "dcb.redisHost" . | quote }}
- name: WORKSPACE_INSTANCE
  value: {{ include "dcb.workspaceInstance" . | quote }}
- name: DASHBOARD_BASE_URL
  value: {{ .Values.dashboard.baseUrl | quote }}
- name: DASHBOARD_ADMINS
  value: {{ join "," .Values.dashboard.admins | quote }}
- name: DASHBOARD_DISCORD_CLIENT_ID
  value: {{ .Values.dashboard.discord.clientId | quote }}
- name: DASHBOARD_SESSION_IDLE_MINUTES
  value: {{ include "dcb.wholeNumber" (list "dashboard.session.idleMinutes" .Values.dashboard.session.idleMinutes) | quote }}
- name: DASHBOARD_SESSION_MAX_HOURS
  value: {{ include "dcb.wholeNumber" (list "dashboard.session.maxHours" .Values.dashboard.session.maxHours) | quote }}
- name: DASHBOARD_TRUSTED_PROXIES
  value: {{ include "dcb.trustedProxies" . | quote }}
- name: DASHBOARD_DISCORD_CLIENT_SECRET
  valueFrom:
    secretKeyRef:
      name: {{ include "dcb.dashboardSecretName" . }}
      key: DASHBOARD_DISCORD_CLIENT_SECRET
{{- with include "dcb.redisSecretName" . }}
- name: REDIS_PASSWORD
  valueFrom:
    secretKeyRef:
      name: {{ . }}
      key: REDIS_PASSWORD
{{- end }}
{{- end }}

{{/*
What the dashboard cannot work (or be safe) without fails the render.
configmap.yaml includes this, so every render runs it.
*/}}
{{- define "dcb.checkDashboard" -}}
{{- if .Values.dashboard.enabled }}
{{- if not .Values.dashboard.baseUrl }}
{{- fail "dashboard.baseUrl is empty: set it to the address people open, e.g. https://bot-admin.example.com" }}
{{- end }}
{{- $url := .Values.dashboard.baseUrl | toString }}
{{- /* The same shapes dashboard/config.py starts with: a pod that refuses its
     address is worse than a render that does */}}
{{- if regexMatch "^https?://\\[" $url }}
{{- fail (printf "dashboard.baseUrl cannot be an IPv6 address. Use a host name. Got %q" $url) }}
{{- end }}
{{- if not (or (regexMatch "^https://[^/?#@:\\s\\[\\]]+(:[0-9]+)?/*$" $url) (regexMatch "^http://(localhost|127\\.0\\.0\\.1)(:[0-9]+)?/*$" $url)) }}
{{- fail (printf "dashboard.baseUrl must start with https:// (http:// only for localhost or 127.0.0.1) and be only the scheme, host and port, not %q" $url) }}
{{- end }}
{{- if regexMatch "[^\\x00-\\x7F]" $url }}
{{- fail (printf "dashboard.baseUrl must be in plain letters: write the host in its xn-- form, not %q" $url) }}
{{- end }}
{{- /* By its digits: a very long number would not survive a conversion */}}
{{- if and (regexMatch ":[0-9]+/*$" $url) (not (regexMatch ":0*([0-9]{1,4}|[1-5][0-9]{4}|6[0-4][0-9]{3}|65[0-4][0-9]{2}|655[0-2][0-9]|6553[0-5])/*$" $url)) }}
{{- fail (printf "dashboard.baseUrl: the port must be at most 65535, not %q" $url) }}
{{- end }}
{{- range $key, $value := dict "idleMinutes" .Values.dashboard.session.idleMinutes "maxHours" .Values.dashboard.session.maxHours }}
{{- if gt (float64 $value) 1000000000.0 }}
{{- fail (printf "dashboard.session.%s must be at most 1000000000" $key) }}
{{- end }}
{{- end }}
{{- $admins := .Values.dashboard.admins | default list }}
{{- if not (kindIs "slice" $admins) }}
{{- fail "dashboard.admins must be a list of quoted ids, e.g. [\"123456789012345678\"]" }}
{{- end }}
{{- if not $admins }}
{{- fail "dashboard.admins is empty, so nobody could sign in: list the Discord user ids that may, e.g. [\"123456789012345678\"]" }}
{{- end }}
{{- range $admins }}
{{- if not (kindIs "string" .) }}
{{- fail (printf "dashboard.admins: quote every id, e.g. \"123456789012345678\" (with --set, use --set-string or --set-json; got %v)" .) }}
{{- end }}
{{- if not (regexMatch "^[1-9][0-9]{4,24}$" .) }}
{{- fail (printf "dashboard.admins: %q is not a Discord user id" .) }}
{{- end }}
{{- end }}
{{- if not (.Values.dashboard.discord.clientId | default "" | toString | trim) }}
{{- fail "dashboard.discord.clientId is empty: set the login application's id (Discord developer portal)" }}
{{- end }}
{{- if not (kindIs "string" .Values.dashboard.discord.clientId) }}
{{- fail (printf "dashboard.discord.clientId: quote the id (with --set, use --set-string; got %v)" .Values.dashboard.discord.clientId) }}
{{- end }}
{{- if not (or (.Values.dashboard.discord.clientSecret | default "" | toString | trim) .Values.dashboard.existingSecret) }}
{{- fail "the dashboard needs dashboard.discord.clientSecret or dashboard.existingSecret (key DASHBOARD_DISCORD_CLIENT_SECRET)" }}
{{- end }}
{{- if and (not (include "dcb.redisSecretName" .)) (ne (toString .Values.redis.allowNoPassword) "true") }}
{{- fail "dashboard.enabled needs a Redis password: the brain's workspace containers can reach Redis, and whoever reaches it can change the bot's settings without signing in. Set redis.password, or redis.existingSecret (key REDIS_PASSWORD); redis.allowNoPassword=true runs with an open Redis anyway" }}
{{- end }}
{{- end }}
{{- end }}
