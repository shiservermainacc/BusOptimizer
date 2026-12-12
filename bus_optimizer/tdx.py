"""Small, dependency-free TDX client and data-availability probe."""

from __future__ import annotations

import json
import os
import ssl
import time
from dataclasses import dataclass
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from typing import Any
from urllib.error import HTTPError, URLError
from urllib.parse import quote
from urllib.request import Request, urlopen


AUTH_URL = "https://tdx.transportdata.tw/auth/realms/TDXConnect/protocol/openid-connect/token"
API_ROOT = "https://tdx.transportdata.tw/api/basic/v2/Bus"
MAX_429_RETRIES = 2
MAX_RETRY_AFTER_SECONDS = 120


def create_tdx_ssl_context() -> ssl.SSLContext:
    """Keep normal TLS chain/hostname verification, but tolerate legacy CA metadata.

    Python 3.13+ enables VERIFY_X509_STRICT by default. Some otherwise trusted
    Taiwanese CA chains omit Subject Key Identifier on a CA cert, which strict
    mode rejects. Clearing only this compatibility flag does not disable
    certificate verification or hostname checking.
    """
    context = ssl.create_default_context()
    strict_flag = getattr(ssl, "VERIFY_X509_STRICT", 0)
    if strict_flag:
        context.verify_flags &= ~strict_flag
    return context


@dataclass
class ProbeResult:
    name: str
    path: str
    status: str
    count: int | None = None
    sample_keys: list[str] | None = None
    sample: dict[str, Any] | None = None
    detail: str = ""


def _compact(value: Any, *, depth: int = 0) -> Any:
    """Keep diagnostic samples readable when TDX returns polylines or large arrays."""
    if isinstance(value, str) and len(value) > 180:
        return f"{value[:160]}… ({len(value)} chars)"
    if isinstance(value, dict):
        if depth >= 2:
            return f"<{len(value)} fields>"
        items = list(value.items())
        compacted = {key: _compact(item, depth=depth + 1) for key, item in items[:8]}
        if len(items) > 8:
            compacted["…"] = f"{len(items) - 8} more fields"
        return compacted
    if isinstance(value, list):
        compacted = [_compact(item, depth=depth + 1) for item in value[:3]]
        if len(value) > 3:
            compacted.append(f"… {len(value) - 3} more items")
        return compacted
    return value


class TDXClient:
    def __init__(self, client_id: str | None = None, client_secret: str | None = None):
        local_values = self._read_local_env()
        self.client_id = client_id or os.getenv("TDX_CLIENT_ID") or local_values.get("TDX_CLIENT_ID", "")
        self.client_secret = client_secret or os.getenv("TDX_CLIENT_SECRET") or local_values.get("TDX_CLIENT_SECRET", "")
        self._token = ""
        self._token_expires = 0.0

    @staticmethod
    def _read_local_env() -> dict[str, str]:
        """Read only the two TDX settings from an optional project-local .env."""
        values: dict[str, str] = {}
        try:
            with open(".env", encoding="utf-8") as env_file:
                for line in env_file:
                    line = line.strip()
                    if not line or line.startswith("#") or "=" not in line:
                        continue
                    key, value = line.split("=", 1)
                    values[key.strip()] = value.strip().strip("\"'")
        except FileNotFoundError:
            pass
        return values

    @property
    def configured(self) -> bool:
        return bool(self.client_id and self.client_secret)

    def _request_json(self, url: str, *, data: bytes | None = None,
                      headers: dict[str, str] | None = None,
                      max_429_retries: int = MAX_429_RETRIES) -> Any:
        request = Request(url, data=data, headers=headers or {}, method="POST" if data else "GET")
        for attempt in range(max_429_retries + 1):
            try:
                with urlopen(request, timeout=25, context=create_tdx_ssl_context()) as response:
                    return json.loads(response.read().decode("utf-8"))
            except HTTPError as exc:
                if exc.code != 429 or attempt >= max_429_retries:
                    raise
                delay = self._retry_delay(exc, attempt)
                if delay > MAX_RETRY_AFTER_SECONDS:
                    raise
                print(f"TDX 回覆 HTTP 429，等待 {delay} 秒後重試（{attempt + 1}/{MAX_429_RETRIES}）。")
                exc.close()
                time.sleep(delay)
        raise RuntimeError("TDX request retry loop exited unexpectedly")

    @staticmethod
    def _retry_delay(exc: HTTPError, attempt: int) -> int:
        """Use the server's Retry-After value; fall back to capped exponential backoff."""
        retry_after = exc.headers.get("Retry-After", "") if exc.headers else ""
        try:
            return max(1, int(retry_after))
        except (TypeError, ValueError):
            try:
                retry_at = parsedate_to_datetime(retry_after)
                if retry_at.tzinfo is None:
                    retry_at = retry_at.replace(tzinfo=timezone.utc)
                return max(1, int((retry_at - datetime.now(timezone.utc)).total_seconds()))
            except (TypeError, ValueError, OverflowError):
                return min(2 ** (attempt + 1), 30)

    def _get_token(self) -> str:
        if not self.configured:
            raise RuntimeError("請設定 TDX_CLIENT_ID 與 TDX_CLIENT_SECRET 環境變數")
        if self._token and time.time() < self._token_expires - 60:
            return self._token
        form = (f"grant_type=client_credentials&client_id={quote(self.client_id)}"
                f"&client_secret={quote(self.client_secret)}").encode()
        payload = self._request_json(AUTH_URL, data=form,
                                     headers={"Content-Type": "application/x-www-form-urlencoded"})
        self._token = payload["access_token"]
        self._token_expires = time.time() + int(payload.get("expires_in", 3600))
        return self._token

    def get(self, path: str, *, max_429_retries: int = MAX_429_RETRIES) -> Any:
        url = f"{API_ROOT}/{path}?$format=JSON"
        return self._request_json(
            url, headers={"Authorization": f"Bearer {self._get_token()}"},
            max_429_retries=max_429_retries,
        )

    def probe(self, city: str = "Taipei") -> list[ProbeResult]:
        results: list[ProbeResult] = []
        route_path = f"Route/City/{city}"
        route_name = "307"
        try:
            routes = self.get(route_path)
            if isinstance(routes, list) and routes:
                route_obj = routes[0].get("RouteName", {})
                route_name = route_obj.get("Zh_tw") or route_obj.get("En") or route_name
            rows = routes if isinstance(routes, list) else [routes]
            sample = next((row for row in rows if isinstance(row, dict)), {})
            results.append(ProbeResult("路線", route_path, "OK", len(rows), sorted(sample.keys()),
                                       {k: _compact(sample[k]) for k in list(sample)[:10]}))
        except HTTPError as exc:
            detail = exc.read().decode("utf-8", errors="replace")[:300]
            exc.close()
            results.append(ProbeResult("路線", route_path, f"HTTP {exc.code}", detail=detail))
        except (URLError, TimeoutError, ValueError, KeyError, RuntimeError) as exc:
            results.append(ProbeResult("路線", route_path, "ERROR", detail=str(exc)))

        if results[-1].status == "HTTP 429":
            return results

        encoded_route = quote(str(route_name), safe="")
        # TDX requires RouteName for the shape, real-time, ETA, and schedule resources.
        endpoints = [
            ("路線站序", f"StopOfRoute/City/{city}"),
            ("站牌座標", f"Stop/City/{city}"),
            ("路線形狀", f"Shape/City/{city}/{encoded_route}"),
            ("到站預估 ETA", f"EstimatedTimeOfArrival/City/{city}/{encoded_route}"),
            # Taipei is not accepted by the Streaming variant; use its city-wide
            # batch endpoint instead. The response includes route identifiers.
            ("即時車輛位置", f"RealTimeByFrequency/City/{city}"),
            ("路線班表", f"Schedule/City/{city}/{encoded_route}"),
        ]
        for name, path in endpoints:
            try:
                value = self.get(path)
                rows = value if isinstance(value, list) else [value]
                sample = next((row for row in rows if isinstance(row, dict)), {})
                results.append(ProbeResult(name, path, "OK", len(rows), sorted(sample.keys()),
                                           {k: _compact(sample[k]) for k in list(sample)[:10]}))
            except HTTPError as exc:
                body = exc.read().decode("utf-8", errors="replace")[:300]
                retry_after = exc.headers.get("Retry-After", "")
                exc.close()
                detail = body
                if retry_after:
                    detail += f" (Retry-After: {retry_after})"
                results.append(ProbeResult(name, path, f"HTTP {exc.code}", detail=detail))
                if exc.code == 429:
                    # Do not spend more of a potentially exhausted key quota.
                    break
            except (URLError, TimeoutError, ValueError, KeyError, RuntimeError) as exc:
                results.append(ProbeResult(name, path, "ERROR", detail=str(exc)))
        return results
