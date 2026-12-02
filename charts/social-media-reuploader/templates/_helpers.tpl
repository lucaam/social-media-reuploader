{{/* Chart helper templates */}}

{{- define "social-media-reuploader.name" -}}
{{- default .Chart.Name .Values.nameOverride | trunc 63 | trimSuffix "-" -}}
{{- end -}}

{{/*
Fully qualified app name: "<release>-<chart>", or just the release name when it
already contains the chart name (e.g. release "social-media-reuploader").
*/}}
{{- define "social-media-reuploader.fullname" -}}
{{- if .Values.fullnameOverride -}}
{{- .Values.fullnameOverride | trunc 63 | trimSuffix "-" -}}
{{- else -}}
{{- $name := default .Chart.Name .Values.nameOverride -}}
{{- if contains $name .Release.Name -}}
{{- .Release.Name | trunc 63 | trimSuffix "-" -}}
{{- else -}}
{{- printf "%s-%s" .Release.Name $name | trunc 63 | trimSuffix "-" -}}
{{- end -}}
{{- end -}}
{{- end -}}

{{/* Name of the GUI Deployment and Service (a DNS label: max 63 chars). */}}
{{- define "social-media-reuploader.guiFullname" -}}
{{- printf "%s-gui" (include "social-media-reuploader.fullname" . | trunc 59 | trimSuffix "-") -}}
{{- end -}}

{{- define "social-media-reuploader.chart" -}}
{{- printf "%s-%s" .Chart.Name .Chart.Version | replace "+" "_" | trunc 63 | trimSuffix "-" -}}
{{- end -}}

{{/* Common labels. */}}
{{- define "social-media-reuploader.labels" -}}
helm.sh/chart: {{ include "social-media-reuploader.chart" . }}
app.kubernetes.io/name: {{ include "social-media-reuploader.name" . }}
app.kubernetes.io/instance: {{ .Release.Name }}
app.kubernetes.io/version: {{ .Chart.AppVersion | quote }}
app.kubernetes.io/managed-by: {{ .Release.Service }}
{{- end -}}

{{/*
Selector labels of a component ("bot" or "gui"). Kept identical to the
previous chart versions: Deployment selectors are immutable.
Usage: include "social-media-reuploader.selectorLabels" (list $ "bot")
*/}}
{{- define "social-media-reuploader.selectorLabels" -}}
{{- $root := index . 0 -}}
app.kubernetes.io/instance: {{ $root.Release.Name }}
app.kubernetes.io/component: {{ index . 1 }}
{{- end -}}

{{- define "social-media-reuploader.serviceAccountName" -}}
{{- if .Values.serviceAccount.create -}}
{{- default (printf "%s-sa" (include "social-media-reuploader.fullname" .)) .Values.serviceAccount.name -}}
{{- else -}}
{{- default "default" .Values.serviceAccount.name -}}
{{- end -}}
{{- end -}}

{{/* Image of the bot and (unless overridden) of the GUI. */}}
{{- define "social-media-reuploader.image" -}}
{{- printf "%s:%s" .Values.image.repository (.Values.image.tag | default .Chart.AppVersion | toString) -}}
{{- end -}}

{{- define "social-media-reuploader.guiImage" -}}
{{- $repository := .Values.gui.image.repository | default .Values.image.repository -}}
{{- $tag := .Values.gui.image.tag | default .Values.image.tag | default .Chart.AppVersion -}}
{{- printf "%s:%s" $repository ($tag | toString) -}}
{{- end -}}

{{/*
Resource profile of the bot as YAML (use with fromYaml); fails on unknown names.
*/}}
{{- define "social-media-reuploader.profile" -}}
{{- if not (hasKey .Values.resourceProfiles .Values.resourceProfile) -}}
{{- fail (printf "unknown resourceProfile %q: use one of %s" (toString .Values.resourceProfile) (keys .Values.resourceProfiles | sortAlpha | join ", ")) -}}
{{- end -}}
{{- toYaml (index .Values.resourceProfiles .Values.resourceProfile) -}}
{{- end -}}

{{/* Grace period of the bot pod (seconds). */}}
{{- define "social-media-reuploader.gracePeriod" -}}
{{- $profile := include "social-media-reuploader.profile" . | fromYaml -}}
{{- .Values.terminationGracePeriodSeconds | default $profile.terminationGracePeriodSeconds | default 60 | int64 -}}
{{- end -}}

{{/*
String form of a value of the `env` maps. Helm reads numbers of values files
as float64 and would print 52428800 as "5.24288e+07": integral numbers are
rendered as integers, other numbers as they are, booleans as true/false and
lists joined with commas.
*/}}
{{- define "social-media-reuploader.envString" -}}
{{- $value := . -}}
{{- if kindIs "bool" $value -}}
{{- ternary "true" "false" $value -}}
{{- else if kindIs "float64" $value -}}
{{- if eq $value (floor $value) -}}
{{- $value | int64 | toString -}}
{{- else -}}
{{- $value | toString -}}
{{- end -}}
{{- else if kindIs "slice" $value -}}
{{- $items := list -}}
{{- range $value -}}
{{- $items = append $items (include "social-media-reuploader.envString" .) -}}
{{- end -}}
{{- join "," $items -}}
{{- else if kindIs "map" $value -}}
{{- fail "env values must be strings, numbers, booleans or lists" -}}
{{- else if kindIs "invalid" $value -}}
{{- "" -}}
{{- else -}}
{{- $value | toString -}}
{{- end -}}
{{- end -}}

{{/* Keys of the env maps that only the GUI reads. */}}
{{- define "social-media-reuploader.isGuiKey" -}}
{{- if or (hasPrefix "OAUTH_" .) (eq . "SESSION_COOKIE_SECURE") -}}true{{- end -}}
{{- end -}}

{{/*
Render an env map as EnvVar list entries (no leading newline).
Arguments (dict):
  values  the map
  source  its name, for error messages ("env" or "gui.env")
  target  "bot" or "gui"
  skip    keys to leave out
Rules: null values are skipped; PORT and REQUESTS_DB are set by the chart;
secrets never go into the pod spec in plain text (BOT_TOKEN / WEBHOOK_SECRET in
`env` are legacy inputs of the bot Secret); OAUTH_* and SESSION_COOKIE_SECURE
are passed to the GUI only (and skipped when empty, so they cannot shadow the
GUI Secret).
*/}}
{{- define "social-media-reuploader.renderEnv" -}}
{{- $managed := dict "PORT" "containerPort / gui.port" "REQUESTS_DB" "db.pvc.mountPath and db.fileName" -}}
{{- $secrets := dict "BOT_TOKEN" "secret.name or secret.botToken" "WEBHOOK_SECRET" "secret.webhookSecretKey or secret.webhookSecret" "ADMIN_TOKEN" "gui.secrets.adminToken or gui.existingSecret" "SECRET_KEY" "gui.secrets.secretKey or gui.existingSecret" "OAUTH_CLIENT_SECRET" "gui.secrets.oauthClientSecret or gui.existingSecret" -}}
{{- $legacyBotInputs := list "BOT_TOKEN" "WEBHOOK_SECRET" -}}
{{- $entries := list -}}
{{- range $key, $value := .values -}}
{{- if and (not (kindIs "invalid" $value)) (not (has $key $.skip)) -}}
{{- $string := include "social-media-reuploader.envString" $value -}}
{{- if hasKey $managed $key -}}
{{- fail (printf "%s.%s is set by the chart: configure it with %s" $.source $key (get $managed $key)) -}}
{{- else if hasKey $secrets $key -}}
{{- if and $string (not (and (eq $.source "env") (has $key $legacyBotInputs))) -}}
{{- fail (printf "%s.%s would put a secret in plain text into the pod spec: use %s" $.source $key (get $secrets $key)) -}}
{{- end -}}
{{- else if include "social-media-reuploader.isGuiKey" $key -}}
{{- if and (eq $.target "gui") (ne $string "") -}}
{{- $entries = append $entries (printf "- name: %s\n  value: %s" $key ($string | quote)) -}}
{{- end -}}
{{- else -}}
{{- $entries = append $entries (printf "- name: %s\n  value: %s" $key ($string | quote)) -}}
{{- end -}}
{{- end -}}
{{- end -}}
{{- join "\n" $entries -}}
{{- end -}}

{{/* Name of the Secret holding the bot token. */}}
{{- define "social-media-reuploader.botSecretName" -}}
{{- .Values.secret.name | default (printf "%s-secret" (include "social-media-reuploader.fullname" .)) -}}
{{- end -}}

{{/* Bot token given as a value (secret.botToken or the legacy env.BOT_TOKEN). */}}
{{- define "social-media-reuploader.botTokenValue" -}}
{{- $env := .Values.env | default dict -}}
{{- .Values.secret.botToken | default (get $env "BOT_TOKEN") | default "" | toString -}}
{{- end -}}

{{- define "social-media-reuploader.webhookSecretValue" -}}
{{- $env := .Values.env | default dict -}}
{{- .Values.secret.webhookSecret | default (get $env "WEBHOOK_SECRET") | default "" | toString -}}
{{- end -}}

{{/* "true" when the chart creates the bot Secret. */}}
{{- define "social-media-reuploader.createBotSecret" -}}
{{- if or .Values.secret.create (and (include "social-media-reuploader.botTokenValue" .) (not .Values.secret.name)) -}}true{{- end -}}
{{- end -}}

{{/* "true" when the bot reads BOT_TOKEN from a Secret. */}}
{{- define "social-media-reuploader.useBotSecret" -}}
{{- if or (include "social-media-reuploader.createBotSecret" .) .Values.secret.name -}}true{{- end -}}
{{- end -}}

{{/* Name of the Secret with the GUI credentials. */}}
{{- define "social-media-reuploader.guiSecretName" -}}
{{- .Values.gui.existingSecret | default .Values.gui.secretName | default (printf "%s-gui-secret" (include "social-media-reuploader.fullname" .)) -}}
{{- end -}}

{{/* "true" when the chart creates the GUI Secret. */}}
{{- define "social-media-reuploader.createGuiSecret" -}}
{{- if and .Values.gui.enabled (not (.Values.gui.existingSecret | default .Values.gui.secretName)) -}}true{{- end -}}
{{- end -}}

{{/* Path of the SQLite DB inside both containers. */}}
{{- define "social-media-reuploader.dbPath" -}}
{{- printf "%s/%s" (.Values.db.pvc.mountPath | default "/app/data" | trimSuffix "/") (.Values.db.fileName | default "requests.db") -}}
{{- end -}}

{{/* Claim name of the DB volume. */}}
{{- define "social-media-reuploader.dbClaimName" -}}
{{- .Values.db.pvc.existingClaim | default (printf "%s-data" (include "social-media-reuploader.fullname" .)) -}}
{{- end -}}

{{/* Effective TMP_DIR of the bot. */}}
{{- define "social-media-reuploader.tmpDir" -}}
{{- $env := .Values.env | default dict -}}
{{- include "social-media-reuploader.envString" (get $env "TMP_DIR" | default "/tmp/telegram_downloader") -}}
{{- end -}}

{{/*
Backend (Service name and port) of a route: "gui" (default) or "bot".
Usage: include "social-media-reuploader.backend" (list $ "gui") | fromYaml
*/}}
{{- define "social-media-reuploader.backend" -}}
{{- $root := index . 0 -}}
{{- $target := index . 1 | default "gui" -}}
{{- if eq $target "gui" -}}
{{- if not $root.Values.gui.enabled -}}
{{- fail "a route targets the GUI (service: gui) but gui.enabled is false" -}}
{{- end -}}
name: {{ include "social-media-reuploader.guiFullname" $root }}
port: {{ $root.Values.gui.port | int64 }}
{{- else if eq $target "bot" -}}
name: {{ include "social-media-reuploader.fullname" $root }}
port: {{ $root.Values.service.port | int64 }}
{{- else -}}
{{- fail (printf "unknown route service %q: use gui or bot" $target) -}}
{{- end -}}
{{- end -}}

{{/* Bot pod affinity: custom, or "prefer the GUI's node" when the GUI runs. */}}
{{- define "social-media-reuploader.botAffinity" -}}
{{- if .Values.affinity -}}
{{- toYaml .Values.affinity -}}
{{- else if and .Values.gui.enabled .Values.gui.colocateWithBot -}}
podAffinity:
  preferredDuringSchedulingIgnoredDuringExecution:
    - weight: 100
      podAffinityTerm:
        labelSelector:
          matchLabels:
            {{- include "social-media-reuploader.selectorLabels" (list . "gui") | nindent 12 }}
        topologyKey: kubernetes.io/hostname
{{- end -}}
{{- end -}}

{{/* GUI pod affinity: custom, or required co-location with the bot. */}}
{{- define "social-media-reuploader.guiAffinity" -}}
{{- if .Values.gui.affinity -}}
{{- toYaml .Values.gui.affinity -}}
{{- else if .Values.gui.colocateWithBot -}}
podAffinity:
  requiredDuringSchedulingIgnoredDuringExecution:
    - labelSelector:
        matchLabels:
          {{- include "social-media-reuploader.selectorLabels" (list . "bot") | nindent 10 }}
      topologyKey: kubernetes.io/hostname
{{- end -}}
{{- end -}}

{{/* ===========================================================================
VPN egress of the bot (vpn.*, docs/vpn.md): used by deployment.yaml,
vpn-proxy-configmap.yaml and NOTES.txt.
=========================================================================== */}}

{{/*
VPN mode of the bot: "" (vpn.enabled false), "proxy" or "full". It validates
the vpn settings and fails the template on errors: include it before using
them.
*/}}
{{- define "social-media-reuploader.vpnMode" -}}
{{- $vpn := .Values.vpn | default dict -}}
{{- if $vpn.enabled -}}
{{- $mode := toString ($vpn.mode | default "proxy") -}}
{{- $botPort := .Values.containerPort | int -}}
{{- if eq $mode "proxy" -}}
{{- $proxy := $vpn.proxy | default dict -}}
{{- if not $proxy.existingSecret -}}
{{- fail "vpn.mode=proxy needs vpn.proxy.existingSecret: a Secret with the WireGuard configuration file under vpn.proxy.key, e.g. kubectl create secret generic smr-vpn --from-file=wg0.conf=./proton.conf (docs/vpn.md)" -}}
{{- end -}}
{{- include "social-media-reuploader.vpnCheckSecretName" (list "vpn.proxy.existingSecret" $proxy.existingSecret) -}}
{{- $key := include "social-media-reuploader.envString" ($proxy.key | default "wg0.conf") -}}
{{- if or (gt (len $key) 253) (not (regexMatch "^[-._a-zA-Z0-9]+$" $key)) -}}
{{- fail (printf "vpn.proxy.key must be a key of the Secret: letters, digits, '-', '_' and '.', at most 253 characters (got %q)" $key) -}}
{{- end -}}
{{- $env := .Values.env | default dict -}}
{{- if include "social-media-reuploader.envString" (get $env "YTDLP_PROXY") -}}
{{- fail (printf "env.YTDLP_PROXY is set, but vpn.mode=proxy points YTDLP_PROXY at the wireproxy sidecar (%s): remove env.YTDLP_PROXY, or use vpn.mode=full to keep your own proxy" (include "social-media-reuploader.vpnProxyUrl" .)) -}}
{{- end -}}
{{- range .Values.extraEnv -}}
{{- if eq (toString .name) "YTDLP_PROXY" -}}
{{- fail "extraEnv sets YTDLP_PROXY, but vpn.mode=proxy points it at the wireproxy sidecar: remove it from extraEnv" -}}
{{- end -}}
{{- end -}}
{{- $port := include "social-media-reuploader.vpnPort" (list "vpn.proxy.port" $proxy.port) | int -}}
{{- $health := include "social-media-reuploader.vpnPort" (list "vpn.proxy.healthPort" $proxy.healthPort) | int -}}
{{- if or (eq $port $health) (eq $port $botPort) (eq $health $botPort) -}}
{{- fail (printf "vpn.proxy.port (%d), vpn.proxy.healthPort (%d) and containerPort (%d) must differ: the containers of the pod share its network" $port $health $botPort) -}}
{{- end -}}
{{- if and $proxy.checkAlive (lt ($proxy.checkAliveInterval | int) 1) -}}
{{- fail "vpn.proxy.checkAliveInterval must be at least 1 (seconds)" -}}
{{- end -}}
{{- else if eq $mode "full" -}}
{{- if not $vpn.nativeSidecar -}}
{{- fail "vpn.mode=full needs vpn.nativeSidecar=true (native sidecars, Kubernetes 1.29 or later): as a plain container gluetun cannot hold the bot back, which would start and reach the network before gluetun's firewall (kill switch) is up, or with no firewall at all when gluetun fails to start" -}}
{{- end -}}
{{- $full := $vpn.full | default dict -}}
{{- if not $full.existingSecret -}}
{{- fail "vpn.mode=full needs vpn.full.existingSecret: a Secret with gluetun's credentials as environment variables (VPN_SERVICE_PROVIDER, VPN_TYPE, WIREGUARD_PRIVATE_KEY, ...; docs/vpn.md)" -}}
{{- end -}}
{{- include "social-media-reuploader.vpnCheckSecretName" (list "vpn.full.existingSecret" $full.existingSecret) -}}
{{- $dns := toString ($full.dns | default "gluetun") -}}
{{- if not (has $dns (list "gluetun" "cluster")) -}}
{{- fail (printf "vpn.full.dns must be gluetun or cluster (got %q)" $dns) -}}
{{- end -}}
{{- $subnets := $full.outboundSubnets | default list -}}
{{- if not (kindIs "slice" $subnets) -}}
{{- fail "vpn.full.outboundSubnets must be a list of CIDRs, e.g. [10.96.0.0/12, 10.244.0.0/16]" -}}
{{- end -}}
{{- range $subnets -}}
{{- if not (include "social-media-reuploader.vpnIsCIDR" .) -}}
{{- fail (printf "vpn.full.outboundSubnets: %q is not a CIDR (address/prefix length, e.g. 10.96.0.10/32 or 10.96.0.0/12)" (include "social-media-reuploader.envString" .)) -}}
{{- end -}}
{{- end -}}
{{- if and (eq $dns "cluster") (not $subnets) -}}
{{- fail "vpn.full.dns=cluster needs the address of the cluster DNS Service (or the Service CIDR) in vpn.full.outboundSubnets: gluetun's firewall blocks it otherwise" -}}
{{- end -}}
{{- $inputPorts := $full.inputPorts | default list -}}
{{- if not (kindIs "slice" $inputPorts) -}}
{{- fail "vpn.full.inputPorts must be a list of ports, e.g. [9100]" -}}
{{- end -}}
{{- range $inputPorts -}}
{{- $_ := include "social-media-reuploader.vpnPort" (list "vpn.full.inputPorts" .) -}}
{{- end -}}
{{- if has $botPort (list 53 8000 9999) -}}
{{- fail (printf "containerPort %d is taken by gluetun in the pod (53 DNS, 8000 control server, 9999 health server): choose another one" $botPort) -}}
{{- end -}}
{{- /* Keys of vpn.full.env the chart sets (gluetun settings that keep the
kill switch and the managed settings in place): key -> what instead. */ -}}
{{- $managed := dict -}}
{{- $_ := set $managed "FIREWALL_ENABLED_DISABLING_IT_SHOOTS_YOU_IN_YOUR_FOOT" "gluetun's firewall (the kill switch) is always on" -}}
{{- $_ := set $managed "FIREWALL_INPUT_PORTS" "use vpn.full.inputPorts" -}}
{{- $_ := set $managed "FIREWALL_OUTBOUND_SUBNETS" "use vpn.full.outboundSubnets" -}}
{{- $_ := set $managed "EXTRA_SUBNETS" "use vpn.full.outboundSubnets" -}}
{{- $_ := set $managed "FIREWALL_VPN_INPUT_PORTS" "no port of the pod is open to the VPN side" -}}
{{- $_ := set $managed "DNS_KEEP_NAMESERVER" "use vpn.full.dns" -}}
{{- $_ := set $managed "HEALTH_SERVER_ADDRESS" "the probes use gluetun's health server on 127.0.0.1:9999" -}}
{{- $_ := set $managed "HTTP_CONTROL_SERVER_ADDRESS" "the control server stays on 127.0.0.1:8000, inside the pod" -}}
{{- $_ := set $managed "HTTP_CONTROL_SERVER_AUTH_DEFAULT_ROLE" "every route of the control server needs a random key nobody knows" -}}
{{- $_ := set $managed "HTTP_CONTROL_SERVER_AUTH_CONFIG_FILEPATH" "the control server has no other roles" -}}
{{- $userEnv := $full.env | default dict -}}
{{- if not (kindIs "map" $userEnv) -}}
{{- fail "vpn.full.env must be a map of gluetun settings, e.g. {SERVER_COUNTRIES: Netherlands}" -}}
{{- end -}}
{{- range $key, $value := $userEnv -}}
{{- if not (regexMatch "^[A-Z][A-Z0-9_]*$" $key) -}}
{{- fail (printf "vpn.full.env: %q is not a gluetun setting name (upper case letters, digits and _, starting with a letter)" $key) -}}
{{- end -}}
{{- if not (kindIs "invalid" $value) -}}
{{- if hasKey $managed $key -}}
{{- fail (printf "vpn.full.env.%s is set by the chart: %s" $key (get $managed $key)) -}}
{{- else if regexMatch "PASSWORD|PASSPHRASE|PRIVATE_KEY|PRESHARED_KEY|TOKEN|SECRET|API_?KEY|^OPENVPN_(USER|KEY|CERT|ENCRYPTED_KEY)$" $key -}}
{{- fail (printf "vpn.full.env.%s would put a secret in plain text into the pod spec: put it in the Secret vpn.full.existingSecret" $key) -}}
{{- end -}}
{{- end -}}
{{- end -}}
{{- else -}}
{{- fail (printf "vpn.mode must be proxy or full (got %q)" $mode) -}}
{{- end -}}
{{- include "social-media-reuploader.vpnCheckNetworkPolicy" (list . $mode) -}}
{{- $mode -}}
{{- end -}}
{{- end -}}

{{/*
Fails unless the value is a Secret name (a DNS subdomain): (list "setting" value).
*/}}
{{- define "social-media-reuploader.vpnCheckSecretName" -}}
{{- $name := include "social-media-reuploader.envString" (index . 1) -}}
{{- if or (gt (len $name) 253) (not (regexMatch "^[a-z0-9]([-a-z0-9]*[a-z0-9])?(\\.[a-z0-9]([-a-z0-9]*[a-z0-9])?)*$" $name)) -}}
{{- fail (printf "%s must be the name of a Secret: lower case letters, digits, '-' and '.', at most 253 characters (got %q)" (index . 0) $name) -}}
{{- end -}}
{{- end -}}

{{/*
A port (1-65535), given as a number or as a string of digits: (list "setting"
value). Prints the port; fails on anything else.
*/}}
{{- define "social-media-reuploader.vpnPort" -}}
{{- $value := index . 1 -}}
{{- $string := "" -}}
{{- if not (or (kindIs "map" $value) (kindIs "slice" $value)) -}}
{{- $string = include "social-media-reuploader.envString" $value -}}
{{- end -}}
{{- if not (and (regexMatch "^[0-9]{1,5}$" $string) (ge (atoi $string) 1) (le (atoi $string) 65535)) -}}
{{- fail (printf "%s: %q is not a port (1-65535)" (index . 0) (toString $value)) -}}
{{- end -}}
{{- atoi $string -}}
{{- end -}}

{{/* "true" when the value is an IPv4 or IPv6 CIDR (address/prefix length). */}}
{{- define "social-media-reuploader.vpnIsCIDR" -}}
{{- if kindIs "string" . -}}
{{- $octet := "(25[0-5]|2[0-4][0-9]|1[0-9][0-9]|[1-9]?[0-9])" -}}
{{- $v4 := printf "^(%s\\.){3}%s/(3[0-2]|[12]?[0-9])$" $octet $octet -}}
{{- $v6 := "^[0-9A-Fa-f]{0,4}(:[0-9A-Fa-f]{0,4}){2,7}/(12[0-8]|1[01][0-9]|[1-9]?[0-9])$" -}}
{{- if regexMatch $v4 . -}}
true
{{- else if and (regexMatch $v6 .) (contains ":" .) (not (contains ":::" .)) (le (len (regexFindAll "::" . -1)) 1) -}}
true
{{- end -}}
{{- end -}}
{{- end -}}

{{/*
Validates vpn.networkPolicy: (list $ mode). The egress policy is for the full
mode only (in proxy mode the bot reaches Telegram directly).
*/}}
{{- define "social-media-reuploader.vpnCheckNetworkPolicy" -}}
{{- $root := index . 0 -}}
{{- $mode := index . 1 -}}
{{- $policy := $root.Values.vpn.networkPolicy | default dict -}}
{{- $ingress := $policy.ingress | default dict -}}
{{- $egress := $policy.egress | default dict -}}
{{- if and $ingress.enabled (not (kindIs "slice" ($ingress.from | default list))) -}}
{{- fail "vpn.networkPolicy.ingress.from must be a list of NetworkPolicy peers ([] = any source)" -}}
{{- end -}}
{{- if $egress.enabled -}}
{{- if ne $mode "full" -}}
{{- fail "vpn.networkPolicy.egress is for vpn.mode=full only: in proxy mode the bot reaches the Telegram API directly" -}}
{{- end -}}
{{- $vpnPorts := $egress.vpnPorts | default list -}}
{{- if or (not (kindIs "slice" $vpnPorts)) (not $vpnPorts) -}}
{{- fail "vpn.networkPolicy.egress.vpnPorts must list the ports of the VPN servers, e.g. [{protocol: UDP, port: 51820}] for WireGuard: gluetun cannot connect otherwise" -}}
{{- end -}}
{{- range $vpnPorts -}}
{{- if not (kindIs "map" .) -}}
{{- fail "vpn.networkPolicy.egress.vpnPorts entries are maps: {protocol: UDP, port: 51820}" -}}
{{- end -}}
{{- if not (has (toString (.protocol | default "UDP") | upper) (list "UDP" "TCP" "SCTP")) -}}
{{- fail (printf "vpn.networkPolicy.egress.vpnPorts: protocol must be UDP, TCP or SCTP (got %q)" (toString .protocol)) -}}
{{- end -}}
{{- $_ := include "social-media-reuploader.vpnPort" (list "vpn.networkPolicy.egress.vpnPorts" .port) -}}
{{- end -}}
{{- $servers := $egress.vpnServers | default list -}}
{{- if not (kindIs "slice" $servers) -}}
{{- fail "vpn.networkPolicy.egress.vpnServers must be a list of CIDRs ([] = any address)" -}}
{{- end -}}
{{- range $servers -}}
{{- if not (include "social-media-reuploader.vpnIsCIDR" .) -}}
{{- fail (printf "vpn.networkPolicy.egress.vpnServers: %q is not a CIDR (address/prefix length, e.g. 203.0.113.7/32)" (include "social-media-reuploader.envString" .)) -}}
{{- end -}}
{{- end -}}
{{- if not (kindIs "slice" ($egress.extraRules | default list)) -}}
{{- fail "vpn.networkPolicy.egress.extraRules must be a list of NetworkPolicy egress rules" -}}
{{- end -}}
{{- end -}}
{{- end -}}

{{/* Name of a VPN object of the bot: (list $ "suffix"), at most 63 characters. */}}
{{- define "social-media-reuploader.vpnObjectName" -}}
{{- $suffix := index . 1 -}}
{{- printf "%s-%s" (include "social-media-reuploader.fullname" (index . 0) | trunc (int (sub 62 (len $suffix))) | trimSuffix "-") $suffix -}}
{{- end -}}

{{/* Image reference "repository:tag@digest" of a vpn.*.image map. */}}
{{- define "social-media-reuploader.vpnImage" -}}
{{- $ref := .repository -}}
{{- with .tag }}{{ $ref = printf "%s:%s" $ref (toString .) }}{{ end -}}
{{- with .digest }}{{ $ref = printf "%s@%s" $ref . }}{{ end -}}
{{- $ref -}}
{{- end -}}

{{/* YTDLP_PROXY of the bot in VPN proxy mode. */}}
{{- define "social-media-reuploader.vpnProxyUrl" -}}
{{- printf "http://127.0.0.1:%d" (.Values.vpn.proxy.port | int) -}}
{{- end -}}

{{/* ConfigMap with the wireproxy configuration (proxy mode). */}}
{{- define "social-media-reuploader.vpnConfigName" -}}
{{- printf "%s-vpn" (include "social-media-reuploader.fullname" . | trunc 59 | trimSuffix "-") -}}
{{- end -}}

{{/*
Pod securityContext of the bot. In VPN full mode runAsNonRoot moves to the
bot container (botSecurityContext): gluetun runs as root.
*/}}
{{- define "social-media-reuploader.podSecurityContext" -}}
{{- $context := deepCopy (.Values.podSecurityContext | default dict) -}}
{{- if eq (include "social-media-reuploader.vpnMode" .) "full" -}}
{{- $context = omit $context "runAsNonRoot" -}}
{{- end -}}
{{- toYaml $context -}}
{{- end -}}

{{/* securityContext of the bot container (see podSecurityContext). */}}
{{- define "social-media-reuploader.botSecurityContext" -}}
{{- $context := deepCopy (.Values.securityContext | default dict) -}}
{{- $pod := .Values.podSecurityContext | default dict -}}
{{- if and (eq (include "social-media-reuploader.vpnMode" .) "full") (hasKey $pod "runAsNonRoot") (not (hasKey $context "runAsNonRoot")) -}}
{{- $_ := set $context "runAsNonRoot" $pod.runAsNonRoot -}}
{{- end -}}
{{- toYaml $context -}}
{{- end -}}

{{/* Bot pod annotations of the VPN (no leading newline). */}}
{{- define "social-media-reuploader.vpnPodAnnotations" -}}
{{- if include "social-media-reuploader.vpnMode" . -}}
# kubectl logs/exec pick the bot, not the VPN sidecar.
kubectl.kubernetes.io/default-container: social-media-reuploader
checksum/vpn: {{ list .Values.vpn .Values.containerPort (.Files.Get "files/vpn-render.sh") | toJson | sha256sum }}
{{- end -}}
{{- end -}}

{{/* Pod DNS settings in VPN full mode with vpn.full.dns=gluetun. */}}
{{- define "social-media-reuploader.vpnPodDNS" -}}
{{- if and (eq (include "social-media-reuploader.vpnMode" .) "full") (eq (toString (.Values.vpn.full.dns | default "gluetun")) "gluetun") -}}
# Every lookup goes to gluetun's DNS server, upstream through the tunnel.
dnsPolicy: None
dnsConfig:
  nameservers:
    - 127.0.0.1
{{- end -}}
{{- end -}}

{{/*
startupProbe, livenessProbe and readinessProbe of a VPN sidecar as YAML:
(list handler probes), handler a dict (httpGet or exec), probes the
vpn.*.probes map.
*/}}
{{- define "social-media-reuploader.vpnProbes" -}}
{{- $handler := index . 0 -}}
{{- $probes := index . 1 | default dict -}}
{{- $out := dict -}}
{{- range $name := list "startup" "liveness" "readiness" -}}
{{- $_ := set $out (printf "%sProbe" $name) (merge (deepCopy $handler) (get $probes $name | default dict)) -}}
{{- end -}}
{{- toYaml $out -}}
{{- end -}}

{{/*
The VPN sidecar container "vpn", one list entry (no leading newline). With
vpn.nativeSidecar (always in full mode) it is an init container with
restartPolicy: Always.
*/}}
{{- define "social-media-reuploader.vpnSidecar" -}}
{{- $mode := include "social-media-reuploader.vpnMode" . -}}
{{- $native := .Values.vpn.nativeSidecar -}}
{{- if eq $mode "proxy" -}}
{{- $proxy := .Values.vpn.proxy -}}
- name: vpn
  image: {{ include "social-media-reuploader.vpnImage" $proxy.image | quote }}
  imagePullPolicy: {{ $proxy.image.pullPolicy | default "IfNotPresent" }}
  {{- if $native }}
  restartPolicy: Always
  {{- end }}
  args:
    - --config
    - /etc/wireproxy/wireproxy.conf
    - --info
    - {{ printf ":%d" ($proxy.healthPort | int) | quote }}
  ports:
    - name: vpn-health
      containerPort: {{ $proxy.healthPort | int }}
      protocol: TCP
  securityContext:
    {{- toYaml .Values.securityContext | nindent 4 }}
  {{- include "social-media-reuploader.vpnProbes" (list (dict "httpGet" (dict "path" "/readyz" "port" "vpn-health")) $proxy.probes) | nindent 2 }}
  {{- with $proxy.resources }}
  resources:
    {{- toYaml . | nindent 4 }}
  {{- end }}
  volumeMounts:
    - name: vpn-config
      mountPath: /etc/wireproxy
      readOnly: true
    - name: vpn-run
      mountPath: /run/wireproxy
      readOnly: true
{{- else if eq $mode "full" -}}
{{- $full := .Values.vpn.full -}}
{{- $ports := list (.Values.containerPort | int) -}}
{{- range ($full.inputPorts | default list) -}}
{{- $ports = append $ports (include "social-media-reuploader.vpnPort" (list "vpn.full.inputPorts" .) | int) -}}
{{- end -}}
{{- /* vpnMode refuses vpn.nativeSidecar=false in full mode. */ -}}
- name: vpn
  image: {{ include "social-media-reuploader.vpnImage" $full.image | quote }}
  imagePullPolicy: {{ $full.image.pullPolicy | default "IfNotPresent" }}
  restartPolicy: Always
  # files/vpn-gluetun-start.sh: removes the routing rules of a previous gluetun
  # of the pod before gluetun starts, locks the control server with a random
  # key, then runs gluetun.
  command:
    - /bin/sh
    - -c
    - |
      {{- .Files.Get "files/vpn-gluetun-start.sh" | trim | nindent 6 }}
  envFrom:
    - secretRef:
        name: {{ $full.existingSecret | quote }}
  # Variables set here win over the same keys of the Secret: the kill switch
  # and the settings of the chart hold whatever the Secret contains.
  env:
    # gluetun's firewall (kill switch): nothing leaves the pod outside the tunnel.
    - name: FIREWALL_ENABLED_DISABLING_IT_SHOOTS_YOU_IN_YOUR_FOOT
      value: "on"
    # Inbound connections allowed on eth0: probes, metrics and webhook.
    - name: FIREWALL_INPUT_PORTS
      value: {{ include "social-media-reuploader.envString" (uniq $ports) | quote }}
    # Networks reached outside the tunnel ("" = none; EXTRA_SUBNETS is its old name).
    - name: FIREWALL_OUTBOUND_SUBNETS
      value: {{ include "social-media-reuploader.envString" ($full.outboundSubnets | default list) | quote }}
    - name: EXTRA_SUBNETS
      value: ""
    # No port open to connections coming from the VPN side.
    - name: FIREWALL_VPN_INPUT_PORTS
      value: ""
    - name: DNS_KEEP_NAMESERVER
      value: {{ ternary "on" "off" (eq (toString ($full.dns | default "gluetun")) "cluster") | quote }}
    # Health server (probes) and control server: inside the pod only.
    - name: HEALTH_SERVER_ADDRESS
      value: "127.0.0.1:9999"
    - name: HTTP_CONTROL_SERVER_ADDRESS
      value: "127.0.0.1:8000"
    {{- range $key, $value := ($full.env | default dict) }}
    {{- if not (kindIs "invalid" $value) }}
    - name: {{ $key | quote }}
      value: {{ include "social-media-reuploader.envString" $value | quote }}
    {{- end }}
    {{- end }}
  securityContext:
    {{- toYaml $full.securityContext | nindent 4 }}
  {{- include "social-media-reuploader.vpnProbes" (list (dict "exec" (dict "command" (list "/gluetun-entrypoint" "healthcheck"))) $full.probes) | nindent 2 }}
  {{- with $full.resources }}
  resources:
    {{- toYaml . | nindent 4 }}
  {{- end }}
  {{- if $full.tunDevice }}
  volumeMounts:
    - name: vpn-tun
      mountPath: /dev/net/tun
  {{- end }}
{{- end -}}
{{- end -}}

{{/*
Init container that writes the WireGuard file read by wireproxy: the file of
the Secret plus CheckAlive (render.sh of the vpn ConfigMap).
*/}}
{{- define "social-media-reuploader.vpnConfigInit" -}}
{{- $proxy := .Values.vpn.proxy -}}
- name: vpn-config
  image: {{ include "social-media-reuploader.image" . | quote }}
  imagePullPolicy: {{ .Values.image.pullPolicy }}
  command:
    - /bin/sh
    - /etc/wireproxy/render.sh
  env:
    - name: CHECK_ALIVE
      value: {{ include "social-media-reuploader.envString" ($proxy.checkAlive | default list) | quote }}
    - name: CHECK_ALIVE_INTERVAL
      value: {{ $proxy.checkAliveInterval | default 10 | int | toString | quote }}
  securityContext:
    {{- toYaml .Values.securityContext | nindent 4 }}
  resources:
    requests:
      cpu: 10m
      memory: 16Mi
    limits:
      cpu: 100m
      memory: 64Mi
  volumeMounts:
    - name: vpn-config
      mountPath: /etc/wireproxy
      readOnly: true
    - name: vpn-wireguard
      mountPath: /etc/wireguard
      readOnly: true
    - name: vpn-run
      mountPath: /run/wireproxy
{{- end -}}

{{/*
Init containers of the bot pod for the VPN (no leading newline): in proxy
mode vpn-config, then the sidecar when it is native.
*/}}
{{- define "social-media-reuploader.vpnInitContainers" -}}
{{- $mode := include "social-media-reuploader.vpnMode" . -}}
{{- $entries := list -}}
{{- if eq $mode "proxy" -}}
{{- $entries = append $entries (include "social-media-reuploader.vpnConfigInit" .) -}}
{{- end -}}
{{- if and $mode .Values.vpn.nativeSidecar -}}
{{- $entries = append $entries (include "social-media-reuploader.vpnSidecar" .) -}}
{{- end -}}
{{- join "\n" $entries -}}
{{- end -}}

{{/* Classic VPN sidecar, listed before the bot container (no leading newline). */}}
{{- define "social-media-reuploader.vpnClassicSidecar" -}}
{{- if and (include "social-media-reuploader.vpnMode" .) (not .Values.vpn.nativeSidecar) -}}
{{- include "social-media-reuploader.vpnSidecar" . -}}
{{- end -}}
{{- end -}}

{{/* Environment of the bot container for the VPN (no leading newline). */}}
{{- define "social-media-reuploader.vpnBotEnv" -}}
{{- if eq (include "social-media-reuploader.vpnMode" .) "proxy" -}}
# yt-dlp, the fallback and the share-link resolver use the wireproxy sidecar.
- name: YTDLP_PROXY
  value: {{ include "social-media-reuploader.vpnProxyUrl" . | quote }}
{{- end -}}
{{- end -}}

{{/* Volumes of the VPN (no leading newline). */}}
{{- define "social-media-reuploader.vpnVolumes" -}}
{{- $mode := include "social-media-reuploader.vpnMode" . -}}
{{- if eq $mode "proxy" -}}
- name: vpn-config
  configMap:
    name: {{ include "social-media-reuploader.vpnConfigName" . | quote }}
    defaultMode: 0444
- name: vpn-wireguard
  secret:
    secretName: {{ .Values.vpn.proxy.existingSecret | quote }}
    defaultMode: 0440
    items:
      - key: {{ include "social-media-reuploader.envString" (.Values.vpn.proxy.key | default "wg0.conf") | quote }}
        path: wg0.conf
# The WireGuard file of wireproxy (private key), kept in memory.
- name: vpn-run
  emptyDir:
    medium: Memory
    sizeLimit: 1Mi
{{- else if and (eq $mode "full") .Values.vpn.full.tunDevice -}}
- name: vpn-tun
  hostPath:
    path: /dev/net/tun
    type: CharDevice
{{- end -}}
{{- end -}}
