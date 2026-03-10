import json
import os
import time
from datetime import datetime, timedelta
from functools import wraps
import inspect
from pathlib import Path
from typing import Any

import requests
from mcp.server.fastmcp import FastMCP
from requests.adapters import HTTPAdapter
from urllib3.util.retry import Retry

# Starlette imports for Security Middleware
from starlette.middleware.base import BaseHTTPMiddleware
from starlette.responses import JSONResponse


BASE_DIR = Path(__file__).resolve().parent
BASE_URL = "https://graph.facebook.com/v21.0"
TIMEOUT = int(os.getenv("META_API_TIMEOUT", "30"))
SERVER_PORT = int(os.getenv("PORT", "8000"))
VALID_DATE_PRESETS = {
    "today",
    "yesterday",
    "this_month",
    "last_7d",
    "last_30d",
    "maximum",
}
VALID_LEVELS = {"campaign", "adset", "ad"}
VALID_TREND_METRICS = {"spend", "roas", "cpa", "ctr", "cpc", "clicks", "impressions"}
PRIORITY_ACTIONS = {"purchase", "lead", "link_click", "video_view", "post_engagement"}
MCP_API_KEY = os.getenv("MCP_API_KEY")


def load_dotenv_file() -> None:
    env_path = BASE_DIR / ".env"
    if not env_path.exists():
        return

    for raw_line in env_path.read_text(encoding="utf-8").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        key = key.strip()
        value = value.strip().strip("'").strip('"')
        os.environ.setdefault(key, value)


load_dotenv_file()


def load_clients() -> dict[str, str]:
    clients_json_env = os.getenv("CLIENTS_JSON")
    if clients_json_env:
        try:
            data = json.loads(clients_json_env)
            if isinstance(data, dict):
                return {str(name): str(account_id) for name, account_id in data.items()}
        except json.JSONDecodeError:
            return {}
        return {}

    clients_path = BASE_DIR / "clients.json"
    if not clients_path.exists():
        return {}

    try:
        data = json.loads(clients_path.read_text(encoding="utf-8"))
    except json.JSONDecodeError:
        return {}

    if not isinstance(data, dict):
        return {}

    return {str(name): str(account_id) for name, account_id in data.items()}


CLIENTS = load_clients()


class GraphApiError(Exception):
    def __init__(
        self,
        message: str,
        *,
        code: str = "meta_api_error",
        status_code: int | None = None,
        details: dict[str, Any] | None = None,
    ) -> None:
        super().__init__(message)
        self.code = code
        self.status_code = status_code
        self.details = details or {}


def error_response(code: str, message: str, details: dict[str, Any] | None = None) -> dict[str, Any]:
    return {"ok": False, "error": {"code": code, "message": message, "details": details or {}}}


def success_response(data: dict[str, Any], warnings: list[str] | None = None) -> dict[str, Any]:
    payload: dict[str, Any] = {"ok": True, "data": data}
    if warnings:
        payload["warnings"] = warnings
    return payload


def parse_float(value: Any) -> float:
    try:
        return float(value or 0)
    except (TypeError, ValueError):
        return 0.0


def parse_int(value: Any) -> int:
    try:
        return int(float(value or 0))
    except (TypeError, ValueError):
        return 0


def parse_fb_date(date_str: str | None) -> dict[str, Any]:
    if not date_str:
        return {"raw": None, "display": None, "date": None}

    try:
        parsed = datetime.fromisoformat(date_str) if "T" in date_str else datetime.strptime(date_str[:10], "%Y-%m-%d")
    except ValueError:
        return {"raw": date_str, "display": date_str[:10], "date": None}

    return {
        "raw": date_str,
        "display": parsed.strftime("%d/%m/%Y"),
        "date": parsed.date().isoformat(),
    }


def summarize_actions(actions_list: list[dict[str, Any]] | None) -> list[dict[str, Any]]:
    if not actions_list:
        return []

    summarized: list[dict[str, Any]] = []
    for item in actions_list:
        action_type = str(item.get("action_type", "")).strip()
        if not action_type:
            continue
        if action_type in PRIORITY_ACTIONS or "purchase" in action_type:
            summarized.append({"action_type": action_type, "value": parse_float(item.get("value"))})
    return summarized


def calculate_metrics(data_row: dict[str, Any]) -> dict[str, float]:
    spend = parse_float(data_row.get("spend"))

    purchase_value = 0.0
    for item in data_row.get("action_values", []) or []:
        if item.get("action_type") == "purchase":
            purchase_value += parse_float(item.get("value"))

    purchase_count = 0.0
    for item in data_row.get("actions", []) or []:
        if item.get("action_type") == "purchase":
            purchase_count += parse_float(item.get("value"))

    roas = (purchase_value / spend) if spend > 0 else 0.0
    cpa = (spend / purchase_count) if purchase_count > 0 else 0.0

    return {
        "spend": spend,
        "purchase_value": purchase_value,
        "purchase_count": purchase_count,
        "roas": roas,
        "cpa": cpa,
    }


def resolve_account_id(account_identifier: str) -> str | None:
    normalized = account_identifier.strip()
    if not normalized:
        return None
    if normalized.startswith("act_"):
        return normalized

    lowered = normalized.casefold()

    exact_matches = [acc_id for name, acc_id in CLIENTS.items() if name.casefold() == lowered]
    if len(exact_matches) == 1:
        return exact_matches[0]
    if len(exact_matches) > 1:
        raise GraphApiError(
            "Mais de uma conta corresponde exatamente ao identificador informado.",
            code="account_ambiguous",
            details={"account_identifier": account_identifier},
        )

    partial_matches = [acc_id for name, acc_id in CLIENTS.items() if lowered in name.casefold()]
    if len(partial_matches) == 1:
        return partial_matches[0]
    if len(partial_matches) > 1:
        raise GraphApiError(
            "O identificador da conta é ambíguo. Use o nome exato ou o act_ID.",
            code="account_ambiguous",
            details={"account_identifier": account_identifier, "matches": partial_matches},
        )

    return None


def validate_date_preset(date_preset: str) -> str:
    if date_preset not in VALID_DATE_PRESETS:
        raise GraphApiError(
            "date_preset inválido.",
            code="invalid_params",
            details={"allowed": sorted(VALID_DATE_PRESETS), "received": date_preset},
        )
    return date_preset


def validate_level(level: str | None) -> str | None:
    if level is None:
        return None
    if level not in VALID_LEVELS:
        raise GraphApiError(
            "level inválido.",
            code="invalid_params",
            details={"allowed": sorted(VALID_LEVELS), "received": level},
        )
    return level


def validate_metric(metric: str) -> str:
    if metric not in VALID_TREND_METRICS:
        raise GraphApiError(
            "metric inválida.",
            code="invalid_params",
            details={"allowed": sorted(VALID_TREND_METRICS), "received": metric},
        )
    return metric


class MetaApiClient:
    def __init__(self, access_token: str | None) -> None:
        self.access_token = (access_token or "").strip()
        self.session = requests.Session()
        retry = Retry(
            total=3,
            connect=3,
            read=3,
            backoff_factor=0.5,
            status_forcelist=[429, 500, 502, 503, 504],
            allowed_methods=["GET"],
            raise_on_status=False,
        )
        adapter = HTTPAdapter(max_retries=retry, pool_connections=10, pool_maxsize=10)
        self.session.mount("https://", adapter)
        self.session.mount("http://", adapter)
        if self.access_token:
            self.session.headers.update({"Authorization": f"Bearer {self.access_token}"})

    def ensure_configured(self) -> None:
        if not self.access_token:
            raise GraphApiError(
                "META_ACCESS_TOKEN não definido. Configure a variável de ambiente ou o arquivo .env.",
                code="auth_missing",
            )

    def get_json(self, path_or_url: str, *, params: dict[str, Any] | None = None) -> dict[str, Any]:
        self.ensure_configured()
        url = path_or_url if path_or_url.startswith("http") else f"{BASE_URL}/{path_or_url.lstrip('/')}"

        try:
            response = self.session.get(url, params=params, timeout=TIMEOUT)
        except requests.RequestException as exc:
            raise GraphApiError(
                "Falha de conexão com a Meta Marketing API.",
                code="network_error",
                details={"reason": str(exc)},
            ) from exc

        try:
            payload = response.json()
        except ValueError:
            payload = {}

        if response.status_code >= 400:
            error_info = payload.get("error", {})
            message = error_info.get("message") or response.text or "Erro desconhecido na Meta API."
            raise GraphApiError(
                message,
                code="meta_api_error",
                status_code=response.status_code,
                details={
                    "type": error_info.get("type"),
                    "code": error_info.get("code"),
                    "error_subcode": error_info.get("error_subcode"),
                    "fbtrace_id": error_info.get("fbtrace_id"),
                },
            )

        return payload

    def get_all_pages(self, path_or_url: str, *, params: dict[str, Any] | None = None) -> list[dict[str, Any]]:
        all_rows: list[dict[str, Any]] = []
        current_target = path_or_url
        current_params = params

        while current_target:
            payload = self.get_json(current_target, params=current_params)
            rows = payload.get("data", []) or []
            if not rows:
                break
            all_rows.extend(rows)
            current_target = payload.get("paging", {}).get("next")
            current_params = None
            if current_target:
                time.sleep(0.05)

        return all_rows


api = MetaApiClient(os.getenv("META_ACCESS_TOKEN"))
mcp = FastMCP(
    "Meta Ads Advanced",
    host="0.0.0.0",
    port=SERVER_PORT,
    json_response=True,
    stateless_http=bool(os.getenv("PORT")),
)


class ApiKeyMiddleware(BaseHTTPMiddleware):
    async def dispatch(self, request, call_next):
        # Ignore health checks or root
        if request.url.path in ["/", "/health"]:
            return await call_next(request)

        if not MCP_API_KEY:
            return await call_next(request)

        # Check for X-API-Key or Authorization: Bearer <key>
        auth_header = request.headers.get("Authorization", "")
        if auth_header.startswith("Bearer "):
            provided_key = auth_header[7:].strip()
        else:
            provided_key = request.headers.get("X-API-Key", "").strip()

        if provided_key != MCP_API_KEY:
            return JSONResponse(
                {
                    "ok": False,
                    "error": {
                        "code": "unauthorized",
                        "message": "API Key inválida ou ausente.",
                        "details": {"hint": "Configure a variável de ambiente MCP_API_KEY no servidor."},
                    },
                },
                status_code=401,
            )

        return await call_next(request)


# Monkey-patch FastMCP to inject middleware when the Starlette app is created
def patch_fastmcp_middleware(mcp_instance):
    original_sse_app = mcp_instance.sse_app
    original_streamable_http_app = mcp_instance.streamable_http_app

    def patched_sse_app(*args, **kwargs):
        app = original_sse_app(*args, **kwargs)
        app.add_middleware(ApiKeyMiddleware)
        return app

    def patched_streamable_http_app(*args, **kwargs):
        app = original_streamable_http_app(*args, **kwargs)
        app.add_middleware(ApiKeyMiddleware)
        return app

    mcp_instance.sse_app = patched_sse_app
    mcp_instance.streamable_http_app = patched_streamable_http_app


if os.getenv("PORT"):
    patch_fastmcp_middleware(mcp)


def execute_tool(fn):
    signature = inspect.signature(fn)

    @wraps(fn)
    def wrapper(*args, **kwargs):
        try:
            return fn(*args, **kwargs)
        except GraphApiError as exc:
            details = dict(exc.details)
            if exc.status_code is not None:
                details["status_code"] = exc.status_code
            return error_response(exc.code, str(exc), details)
        except Exception as exc:  # pragma: no cover
            return error_response("internal_error", "Erro interno inesperado.", {"reason": str(exc)})

    wrapper.__signature__ = signature
    return wrapper


def compute_date_range(date_preset: str, days_ago: int | None) -> dict[str, Any]:
    if days_ago is not None:
        if days_ago <= 0:
            raise GraphApiError(
                "days_ago deve ser maior que zero.",
                code="invalid_params",
                details={"received": days_ago},
            )
        today = datetime.now().date()
        since = today - timedelta(days=days_ago)
        return {
            "label": f"last_{days_ago}d",
            "time_range": {"since": since.isoformat(), "until": today.isoformat()},
        }

    validate_date_preset(date_preset)
    return {"label": date_preset, "date_preset": date_preset}


def normalize_money(amount_minor_units: Any) -> float:
    return parse_int(amount_minor_units) / 100.0


def summarize_campaign(campaign: dict[str, Any]) -> dict[str, Any]:
    start = parse_fb_date(campaign.get("start_time"))
    stop = parse_fb_date(campaign.get("stop_time"))

    duration_days = None
    if start["date"] and stop["date"]:
        duration_days = (
            datetime.fromisoformat(stop["date"]).date() - datetime.fromisoformat(start["date"]).date()
        ).days

    return {
        "id": campaign.get("id"),
        "name": campaign.get("name"),
        "status": campaign.get("status"),
        "objective": campaign.get("objective"),
        "buying_type": campaign.get("buying_type"),
        "budget": {
            "daily": normalize_money(campaign.get("daily_budget")),
            "lifetime": normalize_money(campaign.get("lifetime_budget")),
            "spend_cap": normalize_money(campaign.get("spend_cap")),
        },
        "schedule": {
            "start": start,
            "stop": stop,
            "duration_days": duration_days,
        },
    }


def summarize_adset(adset: dict[str, Any]) -> dict[str, Any]:
    start = parse_fb_date(adset.get("start_time"))
    end = parse_fb_date(adset.get("end_time"))

    duration_days = None
    if start["date"] and end["date"]:
        duration_days = (
            datetime.fromisoformat(end["date"]).date() - datetime.fromisoformat(start["date"]).date()
        ).days

    return {
        "id": adset.get("id"),
        "name": adset.get("name"),
        "status": adset.get("status"),
        "billing_event": adset.get("billing_event"),
        "budget": {
            "daily": normalize_money(adset.get("daily_budget")),
            "lifetime": normalize_money(adset.get("lifetime_budget")),
        },
        "schedule": {
            "start": start,
            "stop": end,
            "duration_days": duration_days,
        },
    }


def summarize_insight_row(row: dict[str, Any], image_url: str | None = None) -> dict[str, Any]:
    metrics = calculate_metrics(row)
    return {
        "date_start": row.get("date_start"),
        "date_stop": row.get("date_stop"),
        "name": row.get("ad_name") or row.get("adset_name") or row.get("campaign_name") or "Geral",
        "campaign_name": row.get("campaign_name"),
        "adset_name": row.get("adset_name"),
        "ad_name": row.get("ad_name"),
        "ad_id": row.get("ad_id"),
        "metrics": {
            **metrics,
            "impressions": parse_int(row.get("impressions")),
            "reach": parse_int(row.get("reach")),
            "clicks": parse_int(row.get("clicks")),
            "frequency": parse_float(row.get("frequency")),
            "ctr": parse_float(row.get("ctr")),
            "cpc": parse_float(row.get("cpc")),
            "cpm": parse_float(row.get("cpm")),
        },
        "actions": summarize_actions(row.get("actions")),
        "cost_per_action_type": summarize_actions(row.get("cost_per_action_type")),
        "image_url": image_url,
    }


def fetch_ad_images(ad_ids: list[str]) -> tuple[dict[str, str], list[str]]:
    images: dict[str, str] = {}
    warnings: list[str] = []
    if not ad_ids:
        return images, warnings

    chunk_size = 50
    for index in range(0, len(ad_ids), chunk_size):
        chunk = ad_ids[index : index + chunk_size]
        payload = api.get_json(
            "",
            params={"ids": ",".join(chunk), "fields": "creative{thumbnail_url,image_url}"},
        )
        for ad_id, ad_info in payload.items():
            creative = ad_info.get("creative", {})
            image_url = creative.get("thumbnail_url") or creative.get("image_url")
            if image_url:
                images[ad_id] = image_url
        missing = [ad_id for ad_id in chunk if ad_id not in images]
        if missing:
            warnings.append(f"Imagem não encontrada para {len(missing)} anúncios no lote {index // chunk_size + 1}.")

    return images, warnings


def build_trend_chart(points: list[dict[str, Any]], metric: str, days: int) -> str:
    values = [parse_float(point["value"]) for point in points]
    if not values:
        return "Sem dados para gerar gráfico."

    max_value = max(values) or 1
    min_value = min(values)
    width = 30
    lines = [f"Grafico de {metric.upper()} (ultimos {days} dias)", f"Min: {min_value:.2f} | Max: {max_value:.2f}", ""]

    for point in points:
        value = parse_float(point["value"])
        filled = int((value / max_value) * width) if max_value else 0
        lines.append(f"{point['date']} | {'#' * filled:<{width}} {value:.2f}")

    return "\n".join(lines)


@mcp.tool()
@execute_tool
def meta_list_clients() -> dict[str, Any]:
    """Lista clientes configurados."""
    clients = [{"name": name, "account_id": account_id} for name, account_id in sorted(CLIENTS.items())]
    return success_response({"count": len(clients), "clients": clients})


@mcp.tool()
@execute_tool
def meta_get_structure(account_identifier: str, campaign_id: str | None = None) -> dict[str, Any]:
    """
    Navegação hierárquica da conta.
    Se campaign_id for informado, retorna adsets e ads da campanha.
    Caso contrário, retorna as campanhas da conta.
    """
    account_id = resolve_account_id(account_identifier)
    if not account_id:
        return error_response(
            "account_not_found",
            "Conta não encontrada.",
            {"account_identifier": account_identifier},
        )

    if not campaign_id:
        campaigns = api.get_all_pages(
            f"{account_id}/campaigns",
            params={
                "fields": "id,name,status,objective,buying_type,daily_budget,lifetime_budget,spend_cap,start_time,stop_time",
                "limit": 50,
            },
        )
        return success_response(
            {
                "account_id": account_id,
                "campaign_count": len(campaigns),
                "campaigns": [summarize_campaign(campaign) for campaign in campaigns],
            }
        )

    adsets = api.get_all_pages(
        f"{campaign_id}/adsets",
        params={"fields": "id,name,status,billing_event,daily_budget,lifetime_budget,start_time,end_time", "limit": 100},
    )
    ads = api.get_all_pages(f"{campaign_id}/ads", params={"fields": "id,name,status,adset_id", "limit": 100})

    return success_response(
        {
            "account_id": account_id,
            "campaign_id": campaign_id,
            "adset_count": len(adsets),
            "ad_count": len(ads),
            "adsets": [summarize_adset(adset) for adset in adsets],
            "ads": [
                {
                    "id": ad.get("id"),
                    "name": ad.get("name"),
                    "status": ad.get("status"),
                    "adset_id": ad.get("adset_id"),
                }
                for ad in ads
            ],
        }
    )


@mcp.tool()
@execute_tool
def meta_get_analytics(
    object_id: str,
    date_preset: str = "maximum",
    days_ago: int | None = None,
    level: str | None = None,
    breakdown_by_time: bool = False,
) -> dict[str, Any]:
    """
    Retorna métricas analíticas para conta, campanha, adset ou anúncio.
    """
    level = validate_level(level)
    date_filter = compute_date_range(date_preset, days_ago)

    params: dict[str, Any] = {
        "fields": ",".join(
            [
                "campaign_name",
                "adset_name",
                "ad_name",
                "ad_id",
                "date_start",
                "date_stop",
                "spend",
                "impressions",
                "clicks",
                "cpc",
                "cpm",
                "ctr",
                "frequency",
                "reach",
                "actions",
                "action_values",
                "cost_per_action_type",
            ]
        ),
        "limit": 100,
    }

    if level:
        params["level"] = level
    if "time_range" in date_filter:
        params["time_range"] = json.dumps(date_filter["time_range"])
    else:
        params["date_preset"] = date_filter["date_preset"]
    if breakdown_by_time:
        params["time_increment"] = "1"

    rows = api.get_all_pages(f"{object_id}/insights", params=params)
    if not rows:
        return success_response(
            {
                "object_id": object_id,
                "level": level,
                "breakdown_by_time": breakdown_by_time,
                "date_filter": date_filter,
                "row_count": 0,
                "rows": [],
                "summary": {},
            }
        )

    image_map: dict[str, str] = {}
    warnings: list[str] = []
    if level == "ad":
        ad_ids = sorted({row.get("ad_id") for row in rows if row.get("ad_id")})
        image_map, warnings = fetch_ad_images(ad_ids)

    normalized_rows = [summarize_insight_row(row, image_map.get(row.get("ad_id"))) for row in rows]
    totals = {
        "spend": round(sum(item["metrics"]["spend"] for item in normalized_rows), 2),
        "purchase_value": round(sum(item["metrics"]["purchase_value"] for item in normalized_rows), 2),
        "purchase_count": round(sum(item["metrics"]["purchase_count"] for item in normalized_rows), 2),
        "clicks": sum(item["metrics"]["clicks"] for item in normalized_rows),
        "impressions": sum(item["metrics"]["impressions"] for item in normalized_rows),
    }
    totals["roas"] = round((totals["purchase_value"] / totals["spend"]) if totals["spend"] else 0.0, 4)
    totals["cpa"] = round((totals["spend"] / totals["purchase_count"]) if totals["purchase_count"] else 0.0, 4)

    return success_response(
        {
            "object_id": object_id,
            "level": level,
            "breakdown_by_time": breakdown_by_time,
            "date_filter": date_filter,
            "row_count": len(normalized_rows),
            "summary": totals,
            "rows": normalized_rows,
        },
        warnings=warnings,
    )


@mcp.tool()
@execute_tool
def meta_get_ad_creative_details(ad_id: str) -> dict[str, Any]:
    """
    Busca detalhes do criativo de um anúncio.
    """
    ad_payload = api.get_json(f"{ad_id}", params={"fields": "creative"})
    creative_id = ad_payload.get("creative", {}).get("id")
    if not creative_id:
        return error_response(
            "creative_not_found",
            "Não foi possível encontrar o criativo deste anúncio.",
            {"ad_id": ad_id},
        )

    creative_payload = api.get_json(
        f"{creative_id}",
        params={"fields": "name,title,body,image_url,thumbnail_url,call_to_action_type,object_story_spec"},
    )
    object_story_spec = creative_payload.get("object_story_spec", {}) or {}
    link_data = object_story_spec.get("link_data", {}) or {}

    title = creative_payload.get("title") or link_data.get("name")
    body = creative_payload.get("body") or link_data.get("message")
    image_url = creative_payload.get("image_url") or creative_payload.get("thumbnail_url") or link_data.get("picture")

    return success_response(
        {
            "ad_id": ad_id,
            "creative_id": creative_id,
            "name": creative_payload.get("name"),
            "title": title,
            "body": body,
            "image_url": image_url,
            "cta": creative_payload.get("call_to_action_type"),
            "object_story_spec": object_story_spec,
        }
    )


@mcp.tool()
@execute_tool
def meta_get_account_balance(account_identifier: str) -> dict[str, Any]:
    """
    Obtém saldo, gasto e limite da conta de anúncios.
    """
    account_id = resolve_account_id(account_identifier)
    if not account_id:
        return error_response(
            "account_not_found",
            "Conta não encontrada.",
            {"account_identifier": account_identifier},
        )

    payload = api.get_json(
        f"{account_id}",
        params={"fields": "name,balance,currency,amount_spent,spend_cap,account_status,min_daily_budget"},
    )

    status_map = {
        1: "active",
        2: "disabled",
        3: "unsettled",
        7: "pending_review",
        8: "pending_settlement",
        9: "grace_period",
    }

    spend_cap = normalize_money(payload.get("spend_cap"))
    amount_spent = normalize_money(payload.get("amount_spent"))

    return success_response(
        {
            "account_id": account_id,
            "name": payload.get("name"),
            "currency": payload.get("currency", "BRL"),
            "balance": normalize_money(payload.get("balance")),
            "amount_spent": amount_spent,
            "spend_cap": spend_cap,
            "remaining_until_cap": round(spend_cap - amount_spent, 2) if spend_cap else None,
            "account_status_code": payload.get("account_status"),
            "account_status": status_map.get(payload.get("account_status"), "unknown"),
            "min_daily_budget": normalize_money(payload.get("min_daily_budget")),
        }
    )


@mcp.tool()
@execute_tool
def meta_get_demographics(object_id: str, date_preset: str = "maximum") -> dict[str, Any]:
    """
    Analisa desempenho por idade, gênero e plataforma.
    """
    validate_date_preset(date_preset)

    demographic_rows = api.get_all_pages(
        f"{object_id}/insights",
        params={
            "fields": "spend,actions,action_values",
            "breakdowns": "age,gender",
            "date_preset": date_preset,
            "limit": 100,
        },
    )
    platform_rows = api.get_all_pages(
        f"{object_id}/insights",
        params={
            "fields": "spend,actions,action_values",
            "breakdowns": "publisher_platform",
            "date_preset": date_preset,
            "limit": 100,
        },
    )

    def serialize_breakdown(rows: list[dict[str, Any]], keys: list[str]) -> list[dict[str, Any]]:
        serialized = []
        for row in rows:
            metrics = calculate_metrics(row)
            serialized.append(
                {
                    "label": " | ".join(str(row.get(key, "N/A")) for key in keys),
                    "dimensions": {key: row.get(key) for key in keys},
                    "metrics": metrics,
                }
            )
        serialized.sort(key=lambda item: item["metrics"]["spend"], reverse=True)
        return serialized

    return success_response(
        {
            "object_id": object_id,
            "date_preset": date_preset,
            "demographics": serialize_breakdown(demographic_rows, ["age", "gender"]),
            "platforms": serialize_breakdown(platform_rows, ["publisher_platform"]),
        }
    )


@mcp.tool()
@execute_tool
def meta_compare_performance(ids_str: str, date_preset: str = "maximum") -> dict[str, Any]:
    """
    Compara performance de múltiplos IDs lado a lado.
    """
    validate_date_preset(date_preset)
    object_ids = [item.strip() for item in ids_str.split(",") if item.strip()]
    if not object_ids:
        return error_response("invalid_params", "Informe ao menos um ID.", {"received": ids_str})

    comparisons = []
    warnings: list[str] = []
    for object_id in object_ids:
        try:
            rows = api.get_all_pages(
                f"{object_id}/insights",
                params={
                    "fields": "campaign_name,adset_name,ad_name,spend,cpc,ctr,actions,action_values",
                    "date_preset": date_preset,
                    "limit": 1,
                },
            )
        except GraphApiError as exc:
            warnings.append(f"{object_id}: {exc}")
            comparisons.append({"object_id": object_id, "available": False})
            continue

        row = rows[0] if rows else {}
        if not row:
            comparisons.append({"object_id": object_id, "available": False})
            continue

        metrics = calculate_metrics(row)
        comparisons.append(
            {
                "object_id": object_id,
                "available": True,
                "name": row.get("ad_name") or row.get("adset_name") or row.get("campaign_name") or object_id,
                "metrics": {
                    **metrics,
                    "ctr": parse_float(row.get("ctr")),
                    "cpc": parse_float(row.get("cpc")),
                },
            }
        )

    return success_response(
        {
            "date_preset": date_preset,
            "count": len(comparisons),
            "comparisons": comparisons,
        },
        warnings=warnings or None,
    )


@mcp.tool()
@execute_tool
def meta_get_trend_chart(object_id: str, metric: str = "spend", days: int = 15) -> dict[str, Any]:
    """
    Gera uma série temporal e um gráfico ASCII simples.
    """
    metric = validate_metric(metric)
    if days <= 0:
        raise GraphApiError("days deve ser maior que zero.", code="invalid_params", details={"received": days})

    today = datetime.now().date()
    since = today - timedelta(days=days)
    rows = api.get_all_pages(
        f"{object_id}/insights",
        params={
            "fields": "date_start,spend,actions,action_values,cpc,ctr,clicks,impressions",
            "time_increment": "1",
            "time_range": json.dumps({"since": since.isoformat(), "until": today.isoformat()}),
            "limit": 100,
        },
    )

    points = []
    for row in rows:
        metrics = calculate_metrics(row)
        if metric == "spend":
            value = metrics["spend"]
        elif metric == "roas":
            value = metrics["roas"]
        elif metric == "cpa":
            value = metrics["cpa"]
        else:
            value = parse_float(row.get(metric))
        points.append({"date": row.get("date_start"), "value": round(value, 4)})

    chart = build_trend_chart(points, metric, days)
    return success_response(
        {
            "object_id": object_id,
            "metric": metric,
            "days": days,
            "points": points,
            "chart": chart,
        }
    )


def validate_startup_configuration() -> None:
    token = (os.getenv("META_ACCESS_TOKEN") or "").strip()
    if not token:
        raise SystemExit("META_ACCESS_TOKEN não definido. Configure a variável de ambiente ou o arquivo .env.")


if __name__ == "__main__":
    validate_startup_configuration()
    if os.getenv("PORT"):
        mcp.run(transport="streamable-http")
    else:
        mcp.run()
