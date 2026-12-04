import os
import time
import logging
import base64
import json
import re
import urllib.parse
import requests
import urllib3
from datetime import datetime

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(message)s",
)
log = logging.getLogger(__name__)

REMNA_BASE_URL = os.environ["REMNA_BASE_URL"].rstrip("/")
REMNA_API_URL = f"{REMNA_BASE_URL}/subscription-settings"
REMNA_TOKEN = os.environ["REMNA_TOKEN"]
GITHUB_RAW_URL = os.environ.get(
    "GITHUB_RAW_URL",
    "https://raw.githubusercontent.com/hydraponique/roscomvpn-happ-routing/refs/heads/main/HAPP/DEFAULT.DEEPLINK",
)
CHECK_INTERVAL = int(os.environ.get("CHECK_INTERVAL", "300"))
CRON_SCHEDULE = os.environ.get("CRON_SCHEDULE", "").strip()
SSL_VERIFY = REMNA_BASE_URL.startswith("https://")

ROUTE_DOMAINS = [d.strip() for d in os.environ.get("ROUTE_DOMAINS", "").split(",") if d.strip()]
ROUTE_OUTBOUND = (os.environ.get("ROUTE_OUTBOUND", "proxy").strip() or "proxy")

REMNA_HEADERS = {
    "Accept": "application/json",
    "Authorization": f"Bearer {REMNA_TOKEN}",
}
ROUTING_HEADER = "routing"

if not SSL_VERIFY:
    urllib3.disable_warnings(urllib3.exceptions.InsecureRequestWarning)
    REMNA_HEADERS["X-Forwarded-Proto"] = "https"
    REMNA_HEADERS["X-Forwarded-For"] = "127.0.0.1"


_DEEPLINK_RE = re.compile(r"^(happ://routing/[^/]+/)(.+)$", re.DOTALL)
_KNOWN_DOMAIN_PREFIXES = {"domain", "full", "keyword", "regexp", "geosite", "ext"}


def _decode_b64(payload: str) -> bytes:
    if "%" in payload:
        payload = urllib.parse.unquote(payload)
    padded = payload + "=" * (-len(payload) % 4)
    try:
        return base64.urlsafe_b64decode(padded)
    except Exception:
        return base64.b64decode(padded)


def decode_deeplink(deeplink: str):
    text = deeplink.strip()
    if text.startswith("{"):
        return json.loads(text), ""
    m = _DEEPLINK_RE.match(text)
    if m:
        prefix, payload = m.group(1), m.group(2)
    else:
        prefix, payload = "", text
    return json.loads(_decode_b64(payload)), prefix


def encode_deeplink(data: dict, prefix: str) -> str:
    raw = json.dumps(data, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
    payload = base64.urlsafe_b64encode(raw).rstrip(b"=").decode("ascii")
    return prefix + payload


def _find_rules(data: dict):
    for key in ("RouteRules", "routeRules", "rules"):
        if isinstance(data.get(key), list):
            return data, key
    for container_key in ("routing", "Routing", "route"):
        container = data.get(container_key)
        if isinstance(container, dict):
            for key in ("rules", "Rules", "RouteRules", "routeRules"):
                if isinstance(container.get(key), list):
                    return container, key
    return None, None


def _normalize_domain(d: str) -> str:
    if ":" in d:
        head = d.split(":", 1)[0].lower()
        if head in _KNOWN_DOMAIN_PREFIXES:
            return d
    return f"domain:{d}"


def inject_route_domains(deeplink: str, domains: list, outbound: str = "proxy") -> str:
    if not domains:
        return deeplink
    try:
        data, prefix = decode_deeplink(deeplink)
    except Exception as exc:
        log.error("Не удалось декодировать deeplink (%s); пропускаю инъекцию доменов", exc)
        return deeplink

    parent, key = _find_rules(data)
    if parent is None:
        log.error("В deeplink нет массива правил; пропускаю инъекцию доменов")
        return deeplink

    rules = parent[key]
    sample = rules[0] if rules else {}

    domain_key = "domain" if "domain" in sample else "Domain"
    outbound_key = "outboundTag" if "outboundTag" in sample else "Outbound"
    type_key = "type" if "type" in sample else None

    norm = [_normalize_domain(d) for d in domains]
    new_rule = {domain_key: norm, outbound_key: outbound}
    if type_key:
        new_rule[type_key] = "field"

    already = bool(rules) and rules[0].get(domain_key) == norm and rules[0].get(outbound_key) == outbound
    if not already:
        rules.insert(0, new_rule)
        log.info("Добавлено правило маршрутизации: %s -> %s", norm, outbound)

    return encode_deeplink(data, prefix)


def load_squad_configs() -> list:
    squads = []
    i = 1
    while True:
        uuid = os.environ.get(f"SQUAD_{i}_UUID", "").strip()
        url = os.environ.get(f"SQUAD_{i}_URL", "").strip()
        if not uuid or not url:
            break
        squads.append({
            "uuid": uuid,
            "url": url,
            "current_routing": None,
            "response_headers_add": {},
            "response_headers_remove": [],
        })
        i += 1
    return squads


def get_routing_header(headers: dict | None) -> str:
    for key, value in (headers or {}).items():
        if key.lower() == ROUTING_HEADER:
            return (value or "").strip()
    return ""


def with_routing_header(headers: dict | None, routing: str) -> dict:
    merged = {k: v for k, v in (headers or {}).items() if k.lower() != ROUTING_HEADER}
    merged[ROUTING_HEADER] = routing
    return merged


def get_remna_settings() -> dict:
    resp = requests.get(REMNA_API_URL, headers=REMNA_HEADERS, timeout=30, verify=SSL_VERIFY)
    resp.raise_for_status()
    return resp.json()


def patch_remna_settings(payload: dict) -> dict:
    resp = requests.patch(
        REMNA_API_URL,
        headers={**REMNA_HEADERS, "Content-Type": "application/json"},
        json=payload, timeout=30, verify=SSL_VERIFY,
    )
    resp.raise_for_status()
    return resp.json()


def get_external_squad(squad_uuid: str) -> dict:
    resp = requests.get(
        f"{REMNA_BASE_URL}/external-squads/{squad_uuid}",
        headers=REMNA_HEADERS, timeout=30, verify=SSL_VERIFY,
    )
    resp.raise_for_status()
    return resp.json()


def patch_external_squad(squad_uuid: str, response_headers_add: dict, response_headers_remove: list) -> dict:
    payload = {"uuid": squad_uuid, "responseHeadersAdd": response_headers_add}
    filtered_remove = [h for h in response_headers_remove if h.lower() != ROUTING_HEADER]
    if filtered_remove != response_headers_remove:
        payload["responseHeadersRemove"] = filtered_remove
    resp = requests.patch(
        f"{REMNA_BASE_URL}/external-squads",
        headers={**REMNA_HEADERS, "Content-Type": "application/json"},
        json=payload, timeout=30, verify=SSL_VERIFY,
    )
    resp.raise_for_status()
    return resp.json()


def get_github_deeplink(url: str) -> str:
    resp = requests.get(url, timeout=30)
    resp.raise_for_status()
    raw = resp.text.strip()
    return inject_route_domains(raw, ROUTE_DOMAINS, ROUTE_OUTBOUND)


def run_cycle(settings_uuid: str, state: dict, squads: list) -> None:
    try:
        github_deeplink = get_github_deeplink(GITHUB_RAW_URL)
        log.info("Получен deeplink с GitHub (%d символов)", len(github_deeplink))
        if github_deeplink != state["current_routing"]:
            log.info("Роутинг изменился! Обновляю настройки подписки...")
            updated_headers = with_routing_header(state["custom_response_headers"], github_deeplink)
            patch_remna_settings({"uuid": settings_uuid, "customResponseHeaders": updated_headers})
            state["custom_response_headers"] = updated_headers
            state["current_routing"] = github_deeplink
            log.info("Заголовок routing в настройках подписки успешно обновлён")
        else:
            log.info("Изменений в настройках подписки нет")
    except Exception:
        log.exception("Ошибка в цикле обновления настроек подписки")

    for squad in squads:
        try:
            deeplink = get_github_deeplink(squad["url"])
            if deeplink != squad["current_routing"]:
                log.info("Роутинг изменился для сквада %s! Обновляю...", squad["uuid"])
                updated_headers = with_routing_header(squad["response_headers_add"], deeplink)
                patch_external_squad(squad["uuid"], updated_headers, squad["response_headers_remove"])
                squad["response_headers_add"] = updated_headers
                squad["response_headers_remove"] = [h for h in squad["response_headers_remove"] if h.lower() != ROUTING_HEADER]
                squad["current_routing"] = deeplink
                log.info("Заголовок routing для сквада %s успешно обновлён", squad["uuid"])
            else:
                log.info("Изменений для сквада %s нет", squad["uuid"])
        except Exception:
            log.exception("Ошибка обновления сквада %s", squad["uuid"])


def main():
    log.info("Запуск монитора обновления роутинга")
    log.info("Remna API: %s", REMNA_API_URL)
    log.info("GitHub URL: %s", GITHUB_RAW_URL)
    if ROUTE_DOMAINS:
        log.info("Принудительный VPN-роутинг для: %s (outbound=%s)", ROUTE_DOMAINS, ROUTE_OUTBOUND)
    if CRON_SCHEDULE:
        log.info("Режим: cron '%s'", CRON_SCHEDULE)
    else:
        log.info("Режим: интервал %dс", CHECK_INTERVAL)

    settings = get_remna_settings()
    data = settings.get("response", settings)
    settings_uuid = data["uuid"]
    custom_response_headers = data.get("customResponseHeaders", {}) or {}
    state = {
        "custom_response_headers": custom_response_headers,
        "current_routing": get_routing_header(custom_response_headers),
    }
    log.info("UUID настроек: %s", settings_uuid)

    squads = load_squad_configs()
    log.info("Загружено внешних сквадов: %d", len(squads))
    for squad in squads:
        try:
            data = get_external_squad(squad["uuid"])
            squad_data = data.get("response", data)
            squad["response_headers_add"] = squad_data.get("responseHeadersAdd", {}) or {}
            squad["response_headers_remove"] = squad_data.get("responseHeadersRemove", []) or []
            squad["current_routing"] = get_routing_header(squad["response_headers_add"])
        except Exception:
            log.exception("Не удалось загрузить начальный routing для сквада %s", squad["uuid"])

    if CRON_SCHEDULE:
        from croniter import croniter
        if not croniter.is_valid(CRON_SCHEDULE):
            raise SystemExit(f"Некорректное cron-выражение: {CRON_SCHEDULE!r}")
        run_cycle(settings_uuid, state, squads)
        schedule = croniter(CRON_SCHEDULE, datetime.now())
        while True:
            next_run = schedule.get_next(datetime)
            delay = (next_run - datetime.now()).total_seconds()
            if delay > 0:
                log.info("Следующий запуск в %s (через %dс)",
                         next_run.isoformat(sep=" ", timespec="seconds"), int(delay))
                time.sleep(delay)
            run_cycle(settings_uuid, state, squads)
    else:
        while True:
            run_cycle(settings_uuid, state, squads)
            time.sleep(CHECK_INTERVAL)


if __name__ == "__main__":
    main()
