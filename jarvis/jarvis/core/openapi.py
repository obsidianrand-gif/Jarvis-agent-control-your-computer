"""OpenAPI/Swagger document loading and operation execution for the MCP bridge."""

from __future__ import annotations

import copy
import json
import os
import re
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from urllib.parse import quote, urljoin, urlsplit

import httpx
import yaml
from dotenv import load_dotenv
from jsonschema import Draft202012Validator
from jsonschema.exceptions import ValidationError

from jarvis.core.mcp_client import DomainPolicy
from jarvis.core.net import tls_verify
from jarvis.core.vault import default_vault, vault_value

_HTTP_METHODS = ("get", "post", "put", "patch", "delete", "head", "options", "trace")
_MAX_DOCUMENT_BYTES = 10 * 1024 * 1024
_MAX_RESPONSE_BYTES = 5 * 1024 * 1024


class OpenAPIError(ValueError):
    """A safe OpenAPI loading, validation, or execution error."""


async def _read_bounded(response: httpx.Response, limit: int) -> bytes:
    """Read at most ``limit`` bytes without buffering an unbounded response."""
    chunks: list[bytes] = []
    total = 0
    async for chunk in response.aiter_bytes():
        total += len(chunk)
        if total > limit:
            raise OpenAPIError(f"HTTP response exceeds {limit} bytes")
        chunks.append(chunk)
    return b"".join(chunks)


@dataclass(frozen=True)
class Operation:
    name: str
    operation_id: str
    method: str
    path: str
    operation: dict[str, Any]
    parameters: tuple[dict[str, Any], ...]
    body_schema: dict[str, Any] | None
    input_schema: dict[str, Any]


class OpenAPILoader:
    def __init__(
        self,
        *,
        allowed_domains: tuple[str, ...] = (),
        allow_insecure_local: bool = False,
        timeout_seconds: float = 30,
    ) -> None:
        self.allowed_domains = allowed_domains
        self.allow_insecure_local = allow_insecure_local
        self.timeout_seconds = timeout_seconds
        self._documents: dict[str, dict[str, Any]] = {}

    async def load(self, source: str | Mapping[str, Any]) -> dict[str, Any]:
        if isinstance(source, Mapping):
            document = copy.deepcopy(dict(source))
            self._validate_document(document)
            return document
        if not isinstance(source, str) or not source:
            raise OpenAPIError("OpenAPI source must be a path, URL, or mapping")
        if "://" not in source:
            path = Path(source).expanduser()
            key = str(path.resolve())
            if key in self._documents:
                return copy.deepcopy(self._documents[key])
            try:
                raw = path.read_bytes()
            except OSError as exc:
                raise OpenAPIError(f"cannot read OpenAPI file: {path}") from exc
            if len(raw) > _MAX_DOCUMENT_BYTES:
                raise OpenAPIError("OpenAPI document exceeds 10 MiB")
            document = self._parse(raw)
            self._validate_document(document)
            self._documents[key] = copy.deepcopy(document)
            return document
        parsed = urlsplit(source)
        if parsed.scheme not in {"http", "https"}:
            raise OpenAPIError("OpenAPI URL must use HTTP(S) or a local file path")
        DomainPolicy.validate(
            source,
            self.allowed_domains,
            allow_insecure_local=self.allow_insecure_local,
        )
        if source in self._documents:
            return copy.deepcopy(self._documents[source])
        try:
            async with httpx.AsyncClient(
                timeout=self.timeout_seconds,
                trust_env=False,
                follow_redirects=False,
                verify=tls_verify(),
            ) as client:
                async with client.stream("GET", source) as response:
                    response.raise_for_status()
                    raw = await _read_bounded(response, _MAX_DOCUMENT_BYTES)
        except httpx.HTTPError as exc:
            raise OpenAPIError("could not download OpenAPI document") from exc
        if len(raw) > _MAX_DOCUMENT_BYTES:
            raise OpenAPIError("OpenAPI document exceeds 10 MiB")
        document = self._parse(raw)
        self._validate_document(document)
        self._documents[source] = copy.deepcopy(document)
        return document

    @staticmethod
    def _parse(raw: bytes) -> dict[str, Any]:
        try:
            document = yaml.safe_load(raw.decode("utf-8"))
        except (UnicodeError, yaml.YAMLError) as exc:
            raise OpenAPIError("OpenAPI document is not valid JSON/YAML") from exc
        if not isinstance(document, dict):
            raise OpenAPIError("OpenAPI document must be an object")
        return document

    @staticmethod
    def _validate_document(document: dict[str, Any]) -> None:
        version = str(document.get("openapi", document.get("swagger", "")))
        if not version.startswith(("2.", "3.")) or not isinstance(document.get("paths"), dict):
            raise OpenAPIError("document must be OpenAPI 3.x or Swagger 2.0 with paths")


class OpenAPISpec:
    def __init__(
        self,
        document: dict[str, Any],
        *,
        source: str | None = None,
        loader: OpenAPILoader | None = None,
        base_url: str | None = None,
    ) -> None:
        self.document = document
        self.source = source
        self.loader = loader or OpenAPILoader()
        self._documents: dict[str, dict[str, Any]] = {source or "<memory>": document}
        self.base_url = (base_url or self._discover_base_url()).rstrip("/")
        self.operations: dict[str, Operation] = {}

    @classmethod
    async def from_source(
        cls,
        source: str | Mapping[str, Any],
        *,
        allowed_domains: tuple[str, ...] = (),
        allow_insecure_local: bool = False,
        base_url: str | None = None,
        timeout_seconds: float = 30,
    ) -> OpenAPISpec:
        loader = OpenAPILoader(
            allowed_domains=allowed_domains,
            allow_insecure_local=allow_insecure_local,
            timeout_seconds=timeout_seconds,
        )
        document = await loader.load(source)
        spec = cls(
            document,
            source=source if isinstance(source, str) else None,
            loader=loader,
            base_url=base_url,
        )
        await spec._parse_operations()
        return spec

    def _discover_base_url(self) -> str:
        if self.document.get("servers"):
            servers = self.document["servers"]
            if isinstance(servers, list) and servers and isinstance(servers[0], dict):
                value = servers[0].get("url")
                if isinstance(value, str) and value:
                    if self.source and "://" in self.source and not urlsplit(value).scheme:
                        return urljoin(self.source, value).rstrip("/")
                    return value.rstrip("/")
        if self.document.get("host"):
            # Swagger 2.0: scheme + host + basePath.
            schemes = self.document.get("schemes", ["https"])
            scheme = schemes[0] if isinstance(schemes, list) and schemes else "https"
            base_path = self.document.get("basePath", "")
            return f"{scheme}://{self.document['host']}{base_path}".rstrip("/")
        if self.source and "://" in self.source:
            parsed = urlsplit(self.source)
            return f"{parsed.scheme}://{parsed.netloc}"
        return ""

    async def _dereference(self, ref: str) -> Any:
        if ref.startswith("#"):
            document = self.document
            fragment = ref[1:]
        else:
            target, separator, fragment = ref.partition("#")
            if not separator:
                fragment = ""
            if not target:
                target = self.source or "<memory>"
            elif self.source and "://" in self.source and "://" not in target:
                target = urljoin(self.source, target)
            elif self.source and "://" not in self.source and "://" not in target:
                target = str((Path(self.source).expanduser().parent / target).resolve())
            document = await self.loader.load(target)
            self._documents[target] = document
        current: Any = document
        if fragment:
            if not fragment.startswith("/"):
                raise OpenAPIError(f"unsupported JSON pointer: {ref}")
            for part in fragment[1:].split("/"):
                part = part.replace("~1", "/").replace("~0", "~")
                if isinstance(current, list):
                    try:
                        current = current[int(part)]
                    except (ValueError, IndexError) as exc:
                        raise OpenAPIError(f"unresolvable reference: {ref}") from exc
                elif isinstance(current, dict) and part in current:
                    current = current[part]
                else:
                    raise OpenAPIError(f"unresolvable reference: {ref}")
        return copy.deepcopy(current)

    async def _resolve(self, value: Any, seen: frozenset[str] = frozenset()) -> Any:
        if isinstance(value, list):
            return [await self._resolve(item, seen) for item in value]
        if not isinstance(value, dict):
            return copy.deepcopy(value)
        if "$ref" in value:
            ref = value["$ref"]
            if not isinstance(ref, str):
                raise OpenAPIError("$ref must be a string")
            siblings = {key: item for key, item in value.items() if key != "$ref"}
            if ref in seen:
                # Recursive schemas are represented by a permissive object at the
                # cycle instead of recursing forever.  The outer schema remains
                # validated; recursive values are still JSON-serializable.
                resolved: dict[str, Any] = {"type": "object"}
                resolved.update(siblings)
                return resolved
            target = await self._dereference(ref)
            if isinstance(target, dict):
                target.update(siblings)
            elif siblings:
                raise OpenAPIError(f"cannot apply siblings to non-object reference: {ref}")
            return await self._resolve(target, seen | {ref})
        return {key: await self._resolve(item, seen) for key, item in value.items()}

    @staticmethod
    def _parameter_schema(parameter: dict[str, Any]) -> dict[str, Any]:
        schema = parameter.get("schema")
        if isinstance(schema, dict):
            result = copy.deepcopy(schema)
        else:
            result = {
                key: copy.deepcopy(parameter[key])
                for key in ("type", "format", "items", "enum", "default")
                if key in parameter
            }
            result.setdefault("type", "string")
        if parameter.get("description"):
            result["description"] = parameter["description"]
        return result

    @staticmethod
    def _tool_name(value: str) -> str:
        name = re.sub(r"[^A-Za-z0-9_-]+", "_", value).strip("_") or "operation"
        if name[0].isdigit():
            name = f"op_{name}"
        return name[:120]

    async def _parse_operations(self) -> None:
        paths = await self._resolve(self.document["paths"])
        if not isinstance(paths, dict):
            raise OpenAPIError("paths must be an object")
        used: set[str] = set()
        for path, raw_path_item in paths.items():
            if not isinstance(path, str) or not path.startswith("/") or "?" in path or "#" in path:
                raise OpenAPIError(f"invalid OpenAPI path: {path}")
            if not isinstance(raw_path_item, dict):
                continue
            common = raw_path_item.get("parameters", [])
            for method in _HTTP_METHODS:
                raw_operation = raw_path_item.get(method)
                if not isinstance(raw_operation, dict):
                    continue
                operation = await self._resolve(raw_operation)
                parameters = await self._resolve([*common, *operation.get("parameters", [])])
                if not isinstance(parameters, list):
                    raise OpenAPIError("operation parameters must be a list")
                parameters = [item for item in parameters if isinstance(item, dict)]
                operation_id = str(operation.get("operationId") or f"{method}_{path}")
                name = self._tool_name(operation_id)
                base_name = name
                suffix = 2
                while name in used:
                    name = f"{base_name}_{suffix}"
                    suffix += 1
                used.add(name)
                body_schema = await self._body_schema(operation, parameters)
                request_body = operation.get("requestBody", {})
                body_required = bool(
                    isinstance(request_body, dict) and request_body.get("required")
                ) or any(
                    parameter.get("in") in {"body", "formData"} and parameter.get("required")
                    for parameter in parameters
                )
                input_schema = self._input_schema(
                    parameters, body_schema, body_required=body_required
                )
                self.operations[name] = Operation(
                    name=name,
                    operation_id=operation_id,
                    method=method.upper(),
                    path=path,
                    operation=operation,
                    parameters=tuple(parameters),
                    body_schema=body_schema,
                    input_schema=input_schema,
                )

    async def _body_schema(
        self, operation: dict[str, Any], parameters: list[dict[str, Any]]
    ) -> dict[str, Any] | None:
        request_body = operation.get("requestBody")
        if isinstance(request_body, dict):
            content = request_body.get("content", {})
            if not isinstance(content, dict):
                raise OpenAPIError("requestBody content must be an object")
            if content:
                json_item = next(
                    (
                        (key, value)
                        for key, value in content.items()
                        if key == "application/json" or key.endswith("+json")
                    ),
                    None,
                )
                if json_item is None:
                    media_type = next(iter(content))
                    media = content[media_type]
                else:
                    media_type, media = json_item
                if media_type.startswith("multipart/"):
                    raise OpenAPIError("multipart request bodies require an explicit adapter")
                if not isinstance(media, dict):
                    raise OpenAPIError(f"invalid request body media object: {media_type}")
                schema = media.get("schema")
                if isinstance(schema, dict):
                    return await self._resolve(schema)
                if media_type.startswith("text/") or media_type.endswith("xml"):
                    return {"type": "string"}
                # An omitted schema means any JSON value is valid; do not reject
                # an otherwise usable OpenAPI document.
                return {}
        for parameter in parameters:
            if parameter.get("in") == "body" and isinstance(parameter.get("schema"), dict):
                return await self._resolve(parameter["schema"])
            if parameter.get("in") == "formData":
                properties = {
                    str(item.get("name")): self._parameter_schema(item)
                    for item in parameters
                    if item.get("in") == "formData"
                }
                required = [
                    str(item["name"])
                    for item in parameters
                    if item.get("in") == "formData" and item.get("required")
                ]
                return {
                    "type": "object",
                    "properties": properties,
                    "required": required,
                    "additionalProperties": False,
                }
        return None

    def _input_schema(
        self,
        parameters: list[dict[str, Any]],
        body_schema: dict[str, Any] | None,
        *,
        body_required: bool = False,
    ) -> dict[str, Any]:
        properties: dict[str, Any] = {}
        required: list[str] = []
        names: set[str] = set()
        for parameter in parameters:
            location = parameter.get("in")
            name = parameter.get("name")
            if location in {"path", "query"}:
                if (
                    not isinstance(name, str)
                    or not name
                    or name in names
                    or name in {"body", "path_params", "query"}
                ):
                    raise OpenAPIError(f"ambiguous or invalid parameter name: {name}")
                names.add(name)
                properties[name] = self._parameter_schema(parameter)
                if parameter.get("required") or location == "path":
                    required.append(name)
            elif location == "header":
                if (
                    not isinstance(name, str)
                    or not name
                    or name.lower()
                    in {"authorization", "cookie", "host", "content-length", "connection"}
                ):
                    raise OpenAPIError(f"unsafe or invalid header parameter: {name}")
                if name in names:
                    raise OpenAPIError(f"duplicate parameter name: {name}")
                names.add(name)
                properties[name] = self._parameter_schema(parameter)
                if parameter.get("required"):
                    required.append(name)
            elif location not in {"body", "formData"}:
                raise OpenAPIError(f"unsupported parameter location: {location}")
        if body_schema is not None:
            properties["body"] = copy.deepcopy(body_schema)
            if body_required:
                required.append("body")
        return {
            "type": "object",
            "properties": properties,
            "required": required,
            "additionalProperties": False,
        }

    def validate(self, operation: Operation, arguments: Mapping[str, Any]) -> None:
        try:
            Draft202012Validator(operation.input_schema).validate(dict(arguments))
        except ValidationError as exc:
            location = ".".join(str(part) for part in exc.absolute_path) or "arguments"
            raise OpenAPIError(f"invalid arguments at {location}: {exc.message}") from exc

    def operation_for(self, name_or_id: str) -> Operation | None:
        if name_or_id in self.operations:
            return self.operations[name_or_id]
        return next(
            (
                operation
                for operation in self.operations.values()
                if operation.operation_id == name_or_id
            ),
            None,
        )


class OpenAPIBridge:
    def __init__(
        self,
        spec: OpenAPISpec,
        *,
        allowed_domains: tuple[str, ...] = (),
        allowed_operations: tuple[str, ...] | None = None,
        allow_insecure_local: bool = False,
        timeout_seconds: float = 30,
    ) -> None:
        self.spec = spec
        self.allowed_domains = allowed_domains
        self.allowed_operations = allowed_operations if allowed_operations is not None else ("*",)
        self.allow_insecure_local = allow_insecure_local
        self.timeout_seconds = timeout_seconds
        self._oauth_token: str | None = None

    @classmethod
    async def from_env(cls) -> OpenAPIBridge:
        load_dotenv()
        source = os.getenv("JARVIS_OPENAPI_SPEC", "")
        if not source:
            raise OpenAPIError("JARVIS_OPENAPI_SPEC is required")
        domains = tuple(
            item.strip().lower()
            for item in os.getenv("JARVIS_OPENAPI_ALLOWED_DOMAINS", "").split(",")
            if item.strip()
        )
        allow_local = os.getenv("JARVIS_ALLOW_INSECURE_LOCAL") == "1"
        operations_value = os.getenv("JARVIS_OPENAPI_ALLOWED_OPERATIONS", "*")
        if operations_value == "*":
            operations: tuple[str, ...] | None = ("*",)
        else:
            operations = tuple(item.strip() for item in operations_value.split(",") if item.strip())
        spec = await OpenAPISpec.from_source(
            source,
            allowed_domains=domains,
            allow_insecure_local=allow_local,
            base_url=os.getenv("JARVIS_OPENAPI_BASE_URL", "") or None,
        )
        return cls(
            spec,
            allowed_domains=domains,
            allowed_operations=operations,
            allow_insecure_local=allow_local,
        )

    def allowed(self, operation: Operation) -> bool:
        return (
            "*" in self.allowed_operations
            or operation.name in self.allowed_operations
            or operation.operation_id in self.allowed_operations
        )

    def list_operations(self) -> dict[str, list[str]]:
        return {"operations": sorted(self.spec.operations)}

    def _arguments(
        self, operation: Operation, arguments: Mapping[str, Any], *, legacy: bool = False
    ) -> dict[str, Any]:
        values = dict(arguments)
        if legacy:
            path_values = values.pop("path_params", {}) or {}
            query_values = values.pop("query", {}) or {}
            body = values.pop("body", None)
            for parameter in operation.parameters:
                location = parameter.get("in")
                name = parameter.get("name")
                if location == "path" and name in path_values:
                    values[name] = path_values[name]
                elif location == "query" and name in query_values:
                    values[name] = query_values[name]
            if body is not None:
                values["body"] = body
        if operation.body_schema is not None and "body" not in values:
            properties = operation.body_schema.get("properties", {})
            if isinstance(properties, dict):
                body_values = {
                    key: values.pop(key)
                    for key in list(values)
                    if key in properties
                    and key not in {p.get("name") for p in operation.parameters}
                }
                if body_values:
                    values["body"] = body_values
        self.spec.validate(operation, values)
        return values

    @staticmethod
    def _path(operation: Operation, arguments: Mapping[str, Any]) -> str:
        def replace(match: re.Match[str]) -> str:
            name = match.group(1)
            if name not in arguments:
                raise OpenAPIError(f"missing path parameter: {name}")
            return quote(str(arguments[name]), safe="")

        return re.sub(r"\{([^}]+)\}", replace, operation.path)

    @staticmethod
    def _query(operation: Operation, arguments: Mapping[str, Any]) -> dict[str, Any]:
        return {
            str(parameter["name"]): arguments[parameter["name"]]
            for parameter in operation.parameters
            if parameter.get("in") == "query" and parameter.get("name") in arguments
        }

    @staticmethod
    def _headers(operation: Operation, arguments: Mapping[str, Any]) -> dict[str, str]:
        return {
            str(parameter["name"]): str(arguments[parameter["name"]])
            for parameter in operation.parameters
            if parameter.get("in") == "header" and parameter.get("name") in arguments
        }

    @staticmethod
    def _body_media_type(operation: Operation) -> str:
        if any(parameter.get("in") == "formData" for parameter in operation.parameters):
            return "application/x-www-form-urlencoded"
        request_body = operation.operation.get("requestBody", {})
        if isinstance(request_body, dict):
            content = request_body.get("content", {})
            if isinstance(content, dict) and content:
                json_type = next(
                    (key for key in content if key == "application/json" or key.endswith("+json")),
                    None,
                )
                return json_type or next(iter(content))
        return "application/json"

    async def _auth_headers(self) -> dict[str, str]:
        generic_name = os.getenv("JARVIS_MCP_AUTH_HEADER", "")
        generic_value = os.getenv("JARVIS_MCP_AUTH_VALUE", "")
        if generic_name and generic_value:
            return {generic_name: generic_value}
        bearer = os.getenv("JARVIS_OPENAPI_BEARER_TOKEN", "")
        bearer_vault = os.getenv("JARVIS_OPENAPI_BEARER_VAULT_KEY", "")
        if not bearer and bearer_vault:
            bearer = vault_value(
                default_vault(os.getenv("JARVIS_VAULT_PATH", "~/.local/share/jarvis/vault.age")),
                bearer_vault,
            )
        if bearer:
            return {"Authorization": f"Bearer {bearer}"}
        api_key = os.getenv("JARVIS_OPENAPI_API_KEY", "")
        api_key_vault = os.getenv("JARVIS_OPENAPI_API_KEY_VAULT_KEY", "")
        if not api_key and api_key_vault:
            api_key = vault_value(
                default_vault(os.getenv("JARVIS_VAULT_PATH", "~/.local/share/jarvis/vault.age")),
                api_key_vault,
            )
        if api_key:
            return {os.getenv("JARVIS_OPENAPI_API_KEY_HEADER", "X-API-Key"): api_key}
        token = os.getenv("JARVIS_OPENAPI_OAUTH_TOKEN", "")
        if token:
            return {"Authorization": f"Bearer {token}"}
        return {}

    async def execute(
        self, name_or_id: str, arguments: Mapping[str, Any], *, legacy: bool = False
    ) -> dict[str, Any]:
        operation = self.spec.operation_for(name_or_id)
        if operation is None:
            raise KeyError(f"unknown OpenAPI operation: {name_or_id}")
        if not self.allowed(operation):
            raise PermissionError(f"operation is not allowlisted: {operation.operation_id}")
        values = self._arguments(operation, arguments, legacy=legacy)
        if not self.spec.base_url:
            raise OpenAPIError("OpenAPI base URL is not configured")
        url = self.spec.base_url + self._path(operation, values)
        DomainPolicy.validate(
            url,
            self.allowed_domains,
            allow_insecure_local=self.allow_insecure_local,
        )
        headers = await self._auth_headers()
        headers.update(self._headers(operation, values))
        body = values.get("body")
        try:
            async with httpx.AsyncClient(
                timeout=self.timeout_seconds,
                trust_env=False,
                follow_redirects=False,
                verify=tls_verify(),
            ) as client:
                request_kwargs: dict[str, Any] = {
                    "params": self._query(operation, values),
                    "headers": headers,
                }
                if body is not None:
                    media_type = self._body_media_type(operation)
                    if media_type == "application/x-www-form-urlencoded":
                        request_kwargs["data"] = body
                    elif media_type == "application/json" or media_type.endswith("+json"):
                        request_kwargs["json"] = body
                    else:
                        request_kwargs["content"] = (
                            body
                            if isinstance(body, (str, bytes))
                            else json.dumps(body, default=str)
                        )
                        headers["Content-Type"] = media_type
                async with client.stream(operation.method, url, **request_kwargs) as response:
                    raw = await _read_bounded(response, _MAX_RESPONSE_BYTES)
                    if response.is_error:
                        raise OpenAPIError(f"API returned HTTP {response.status_code}")
        except OpenAPIError:
            raise
        except httpx.HTTPError as exc:
            raise OpenAPIError("API request failed") from exc
        if not raw:
            response_body: Any = None
        else:
            try:
                response_body = json.loads(raw)
            except (UnicodeError, ValueError):
                response_body = raw.decode("utf-8", errors="replace")
        return {"status": response.status_code, "body": response_body}

    async def request(
        self,
        operation_id: str,
        path_params: dict[str, str] | None = None,
        query: dict[str, Any] | None = None,
        body: Any = None,
    ) -> dict[str, Any]:
        return await self.execute(
            operation_id,
            {"path_params": path_params or {}, "query": query or {}, "body": body},
            legacy=True,
        )


__all__ = ["OpenAPIError", "OpenAPIBridge", "OpenAPILoader", "OpenAPISpec", "Operation"]
