"""Data model produced by ingest: everything later stages know about the service."""

from __future__ import annotations

from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field

Json = dict[str, Any]
# JSON schemas in the model have their local `$ref`s inlined. The one exception is recursion:
# a reference back into a schema that is already being expanded stays as
# {"$ref": "#/components/schemas/Name"}. The model carries no components, so a consumer must
# read such a node as "the same shape as the enclosing schema Name" (an ancestor in the same
# tree), not try to resolve it.


class _Frozen(BaseModel):
    model_config = ConfigDict(frozen=True)


class Parameter(_Frozen):
    name: str
    location: Literal["path", "query", "header", "cookie"]
    required: bool
    json_schema: Json | bool  # OpenAPI 3.1 allows the boolean schemas true and false
    # Set when the parameter is described with `content` instead of `schema` (valid OpenAPI);
    # json_schema then holds that media type's schema.
    media_type: str | None = None


class RequestBody(_Frozen):
    required: bool
    # media type -> JSON schema (references already resolved; may be a boolean in 3.1)
    content: dict[str, Json | bool]


class Response(_Frozen):
    status: str  # "200", "404", "default", ...
    description: str
    content: dict[str, Json | bool]


class Operation(_Frozen):
    operation_id: str
    method: str  # upper-case HTTP method
    path: str
    summary: str | None
    description: str | None
    tags: list[str]
    deprecated: bool
    parameters: list[Parameter]
    request_body: RequestBody | None
    responses: list[Response]
    security: list[dict[str, list[str]]]
    # Hash of the fully resolved operation. Changes whenever anything the operation depends
    # on changes (including referenced component schemas); the diff stage keys on it.
    fragment_hash: str

    def required_security(self) -> tuple[tuple[str, ...], ...]:
        """The credentials the spec requires: alternatives, each the schemes that go together.

        Empty when a request may go without one: no security, or an empty requirement among
        the alternatives (`security: [{}]`).
        """
        if not self.security or not all(self.security):
            return ()
        return tuple(tuple(sorted(requirement)) for requirement in self.security)


class DocFile(_Frozen):
    path: str  # relative to the docs root, POSIX separators
    kind: Literal["markdown", "text", "diagram"]
    sha256: str
    text: str


class OAuthFlow(_Frozen):
    """One OAuth2 flow of a security scheme, with the URLs and scopes the spec gives it."""

    token_url: str | None = None
    authorization_url: str | None = None
    refresh_url: str | None = None
    scopes: dict[str, str] = Field(default_factory=dict)  # scope -> what it allows


class SecurityScheme(_Frozen):
    """What the spec says about one security scheme, by the names the spec itself uses.

    It holds what a later stage needs to act on a scheme, as the standard defines it, and not
    the scheme's own description (free text; the description of each scope is kept). Each
    field is read as the spec wrote it, whatever the `type`, and is None (or empty) when the
    spec does not give it or gives it in the wrong form; a later stage reads only the fields
    that belong to the `type`.
    """

    type: str  # apiKey, http, oauth2, openIdConnect or mutualTLS; others are kept as written
    name: str | None = None  # apiKey: the header, query parameter or cookie
    location: str | None = None  # apiKey: "header", "query" or "cookie" (the spec's `in`)
    scheme: str | None = None  # http: "basic", "bearer", ...
    bearer_format: str | None = None
    flows: dict[str, OAuthFlow] = Field(default_factory=dict)  # oauth2: "password", ...
    open_id_connect_url: str | None = None


class ServiceModel(_Frozen):
    title: str
    version: str
    openapi_version: str
    servers: list[str]
    operations: list[Operation]
    docs: list[DocFile]
    spec_hash: str
    # The spec's security schemes by name, as `components.securitySchemes` (a Swagger 2.0
    # `securityDefinitions` is converted). An operation's `security` names them.
    security_schemes: dict[str, SecurityScheme] = Field(default_factory=dict)
