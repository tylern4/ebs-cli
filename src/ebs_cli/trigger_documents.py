"""Strict JSON/YAML authoring documents for trigger create, apply, and export."""

import copy
import json
import re
import sys
from pathlib import Path
from typing import Annotated, Any, BinaryIO, Literal
from uuid import UUID

import yaml
from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    ValidationError,
    ValidationInfo,
    field_validator,
    model_validator,
)

from ebs_cli.client import NAME_LOOKUP_LIMIT, EBSClient
from ebs_cli.errors import CLIError
from ebs_cli.models import SfapiTokenMetadata, Trigger

MAX_DOCUMENT_BYTES = 1024 * 1024
_DOCUMENT_SUFFIXES = {".json": "json", ".yaml": "yaml", ".yml": "yaml"}


class DocumentModel(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)


class JobSpecDocument(DocumentModel):
    # A scheduler-hosted path or an inline script, never a local upload. The
    # response-only derived machine deliberately has no authoring field.
    source: Literal["path", "template"]
    path: str | None = None
    template: str | None = Field(default=None, max_length=MAX_DOCUMENT_BYTES)

    @model_validator(mode="after")
    def validate_source(self) -> "JobSpecDocument":
        if self.source == "path":
            if self.path is None or not self.path.strip():
                raise ValueError("path is required when source is 'path'")
            if self.template is not None and self.template.strip():
                raise ValueError(
                    "job_spec carries both path and template; keep only the source='path' content"
                )
            return self
        if self.template is None or not self.template.strip():
            raise ValueError("template must be nonblank when source is 'template'")
        if self.path is not None and self.path.strip():
            raise ValueError(
                "job_spec carries both path and template; keep only the source='template' content"
            )
        return self


class StartJobOutputDocument(DocumentModel):
    mode: Literal["start_job"]
    job_spec: JobSpecDocument


class CommandSpecDocument(DocumentModel):
    """Template-only command body with an optional literal working directory.

    Referenced paths are deliberately unsupported: the server must render
    the body itself to remove user-authored scheduler directives before
    submission. The optional ``chdir`` is literal — never template-rendered
    or shell-expanded — and carries the same rejections the server applies:
    single-line, no ``#``, nonblank, at most 1024 characters after trimming.
    """

    source: Literal["template"]
    template: str = Field(max_length=MAX_DOCUMENT_BYTES)
    chdir: str | None = None

    @model_validator(mode="after")
    def validate_spec(self) -> "CommandSpecDocument":
        if not self.template.strip():
            raise ValueError("template must be nonblank")
        if self.chdir is None:
            return self
        if "\n" in self.chdir or "\r" in self.chdir:
            raise ValueError("chdir must be a single line without newline or carriage return")
        if "#" in self.chdir:
            raise ValueError("chdir must not contain '#'")
        trimmed = self.chdir.strip()
        if not trimmed:
            raise ValueError("chdir must not be empty or whitespace-only")
        if len(trimmed) > 1024:
            raise ValueError("chdir is too long: at most 1024 characters after trimming")
        self.chdir = trimmed
        return self


class RunCommandOutputDocument(DocumentModel):
    mode: Literal["run_command"]
    command_spec: CommandSpecDocument


class CallbackOutputDocument(DocumentModel):
    mode: Literal["callback"]
    url: str = Field(min_length=1, max_length=2048)

    @model_validator(mode="after")
    def validate_url(self) -> "CallbackOutputDocument":
        if not self.url.lower().startswith(("http://", "https://")):
            raise ValueError("url must start with http:// or https://")
        return self


PipelineOutputDocument = Annotated[
    StartJobOutputDocument | RunCommandOutputDocument | CallbackOutputDocument,
    Field(discriminator="mode"),
]


class MatchersDocument(DocumentModel):
    event_type: str | None = None
    s3_events: list[str] | None = None
    s3_bucket: str | None = None
    path_prefix: str | None = None
    path_glob: str | None = None
    # A raw RE2 regular expression over the complete object key relative
    # to s3_bucket, forwarded verbatim: the CLI never evaluates it and the
    # server stays authoritative for RE2 syntax, the 256-character cap,
    # and the path_prefix/path_glob/path_regex mutual exclusion.
    path_regex: str | None = None
    file_types: list[str] | None = None
    job_states: list[str] | None = None
    job_name: str | None = None
    job_user: str | None = None
    job_account: str | None = None
    user: str | None = None
    group: str | None = None
    raw_yaml: str | None = None


_S3_FILE_TYPE = re.compile(r"\.[a-z0-9]+(\.[a-z0-9]+)*")
_MAX_FILE_TYPE_CHARS = 32
_MAX_PATH_GLOB_CHARS = 256
_MAX_PATH_GLOB_WILDCARDS = 12
# The shared raw-regex cap: the same 256-character bound the structured
# matcher carries, enforced only on the scalar shorthand here.
_MAX_PATH_REGEX_CHARS = 256
# The explicit raw-regex scalar prefix; lowercase only, so a different
# case falls through to the s3:// parser and fails there.
_REGEX_SCALAR_PREFIX = "regex:"


def _s3_regex_matchers(rest: str) -> dict[str, Any]:
    """Translate the explicit ``regex:s3://bucket/<raw>`` scalar.

    Only the bucket split and the shared nonblank/256-character raw cap
    are checked: the raw regular expression is forwarded verbatim (no glob
    decomposition, prefix conversion, wildcard count, or file-type
    inference, and no local evaluation), so every RE2 feature reaches the
    server unchanged. Messages are fixed and never echo the authored
    pattern.
    """
    if not rest.lower().startswith("s3://"):
        raise ValueError("S3 regex matcher scalar must be a full regex:s3://bucket/<pattern> URI")
    rest = rest[len("s3://") :]
    slash = rest.find("/")
    if slash < 0:
        raise ValueError("S3 regex matcher URI must include a slash and a nonblank raw pattern")
    bucket = rest[:slash]
    if not bucket.strip():
        raise ValueError("S3 regex matcher URI must include a nonblank bucket")
    # Everything after the first slash is the raw pattern, including any
    # further slashes and retained literal spaces: only the whole scalar's
    # existing outer whitespace trim has run, nothing inside is trimmed.
    raw = rest[slash + 1 :]
    if not raw.strip():
        raise ValueError("S3 regex matcher URI must include a nonblank raw pattern")
    if len(raw) > _MAX_PATH_REGEX_CHARS:
        raise ValueError("S3 regex matcher pattern must contain at most 256 characters")
    return {"s3_bucket": bucket, "path_regex": raw}


def _s3_pattern_matchers(pattern: str) -> dict[str, Any]:
    """Translate the frontend's bounded S3 glob form without echoing input."""
    rest = pattern.strip()
    if rest.startswith(_REGEX_SCALAR_PREFIX):
        # The explicit raw-RE2 form dispatches before the glob parser so
        # its syntax is never read as glob metacharacters.
        return _s3_regex_matchers(rest[len(_REGEX_SCALAR_PREFIX) :])
    if not rest.lower().startswith("s3://"):
        raise ValueError("S3 matcher scalar must be a full s3://bucket/<key-pattern> URI")
    rest = rest[len("s3://") :]
    slash = rest.find("/")
    if slash < 0:
        if not rest:
            raise ValueError("S3 matcher URI must include a nonblank bucket")
        return {"s3_bucket": rest}
    bucket = rest[:slash]
    if not bucket.strip():
        raise ValueError("S3 matcher URI must include a nonblank bucket")
    rest = rest[slash + 1 :]
    last_star = rest.rfind("*")
    key_part = rest if last_star < 0 else rest[:last_star]
    suffix = "" if last_star < 0 else rest[last_star + 1 :]
    if suffix and (len(suffix) > _MAX_FILE_TYPE_CHARS or _S3_FILE_TYPE.fullmatch(suffix) is None):
        raise ValueError("S3 matcher suffix must be a lowercase dot-suffix of at most 32 characters")
    if sum(character in "*?" for character in rest) > _MAX_PATH_GLOB_WILDCARDS:
        raise ValueError("S3 matcher supports at most 12 * or ? wildcards")
    if len(key_part) > _MAX_PATH_GLOB_CHARS:
        raise ValueError("S3 matcher path must contain at most 256 characters")

    spec: dict[str, Any] = {"s3_bucket": bucket}
    if key_part:
        if any(character in "*?" for character in key_part):
            # A glob covers the full key. Re-add the filename wildcard before a
            # suffix so core's anchored glob leaves that suffix to file_types.
            spec["path_glob"] = f"{key_part}*" if suffix else rest
            if len(spec["path_glob"]) > _MAX_PATH_GLOB_CHARS:
                raise ValueError("S3 matcher path must contain at most 256 characters")
        else:
            spec["path_prefix"] = key_part
    if suffix:
        spec["file_types"] = [suffix]
    return spec


class PipelineDocument(DocumentModel):
    input_type: Literal["s3_bucket_events", "job_events"]
    matchers: MatchersDocument
    outputs: PipelineOutputDocument

    @field_validator("matchers", mode="before")
    @classmethod
    def translate_s3_matcher(cls, value: Any, info: ValidationInfo) -> Any:
        if not isinstance(value, str):
            return value
        if info.data.get("input_type") == "job_events":
            raise ValueError("job-event matchers must be a structured object")
        if info.data.get("input_type") == "s3_bucket_events":
            return _s3_pattern_matchers(value)
        return value


class TriggerDocument(DocumentModel):
    """The complete user-editable state; never a partial update manifest."""

    name: str = Field(min_length=1, max_length=255)
    project: str = Field(min_length=1, max_length=255)
    version: str = Field(default="v1", max_length=64)
    enabled: bool = True
    machine: str | None = None
    sfapi_username: str | None = Field(default=None, min_length=1, max_length=255, pattern=r"^\S+$")
    sfapi_account: str | None = Field(default=None, min_length=1, max_length=255, pattern=r"^\S+$")
    pipeline: PipelineDocument

    @model_validator(mode="after")
    def validate_binding(self) -> "TriggerDocument":
        if self.sfapi_account is not None and self.sfapi_username is None:
            raise ValueError("sfapi_username is required when sfapi_account is set")
        outputs = self.pipeline.outputs
        if outputs.mode == "callback" and (
            self.sfapi_username is not None or self.machine is not None
        ):
            raise ValueError("callback documents cannot set machine or SFAPI credential fields")
        if outputs.mode == "run_command":
            # Core 422s any other machine value and requires the Account
            # outright (the fixed directive header carries none), so the
            # document is rejected before any API call.
            if self.machine != "perlmutter":
                raise ValueError("run_command outputs run only on perlmutter; set machine to 'perlmutter'")
            if self.sfapi_username is None or self.sfapi_account is None:
                raise ValueError(
                    "run_command outputs require an SFAPI credential and an Account selection"
                )
        return self


class _StrictYAMLLoader(yaml.SafeLoader):
    """Safe YAML plus duplicate-key rejection and JSON-style string keys."""

    def construct_mapping(self, node: yaml.MappingNode, deep: bool = False) -> dict[str, Any]:
        if not isinstance(node, yaml.MappingNode):
            raise CLIError("Invalid YAML document: expected an object.", exit_code=2)
        keys: set[str] = set()
        for key_node, _value_node in node.value:
            key = self.construct_object(key_node, deep=deep)
            if not isinstance(key, str):
                raise CLIError("Invalid YAML document: object keys must be strings.", exit_code=2)
            if key in keys:
                raise CLIError(
                    "Invalid trigger document: duplicate object keys are not allowed.", exit_code=2
                )
            keys.add(key)
        return super().construct_mapping(node, deep=deep)


class _EditableYAML(yaml.SafeDumper):
    def ignore_aliases(self, data: Any) -> bool:
        return True


def _represent_string(dumper: _EditableYAML, value: str) -> yaml.ScalarNode:
    return dumper.represent_scalar("tag:yaml.org,2002:str", value, style="|" if "\n" in value else None)


_EditableYAML.add_representer(str, _represent_string)


def _json_object(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    result: dict[str, Any] = {}
    for key, value in pairs:
        if key in result:
            raise CLIError("Invalid trigger document: duplicate object keys are not allowed.", exit_code=2)
        result[key] = value
    return result


def _decode(content: bytes) -> str:
    try:
        return content.decode("utf-8")
    except UnicodeDecodeError:
        raise CLIError("Trigger document must be UTF-8 text.", exit_code=2) from None


def _parse_yaml(text: str) -> Any:
    try:
        documents = 0
        for event in yaml.parse(text, Loader=yaml.SafeLoader):
            if isinstance(event, yaml.events.DocumentStartEvent):
                documents += 1
                if documents > 1:
                    raise CLIError("Trigger document must contain exactly one YAML document.", exit_code=2)
            elif isinstance(event, yaml.events.AliasEvent):
                raise CLIError("YAML aliases and merge shortcuts are not allowed.", exit_code=2)
            elif isinstance(event, yaml.events.ScalarEvent) and (
                event.tag == "tag:yaml.org,2002:merge" or (event.tag is None and event.value == "<<")
            ):
                raise CLIError("YAML aliases and merge shortcuts are not allowed.", exit_code=2)
        return yaml.load(text, Loader=_StrictYAMLLoader)  # noqa: S506 - SafeLoader subclass
    except CLIError:
        raise
    except (yaml.YAMLError, RecursionError):
        raise CLIError("Invalid or unsafe YAML trigger document.", exit_code=2) from None


def parse_trigger_document(content: bytes, syntax: str) -> TriggerDocument:
    """Parse and validate one bounded-syntax document without showing its values."""
    text = _decode(content)
    try:
        if syntax == "json":
            raw = json.loads(
                text,
                object_pairs_hook=_json_object,
                parse_constant=lambda _value: (_ for _ in ()).throw(ValueError("non-finite number")),
            )
        elif syntax == "yaml":
            raw = _parse_yaml(text)
        else:  # Internal callers pass only extension- or option-validated values.
            raise CLIError("Document format must be json or yaml.", exit_code=2)
    except CLIError:
        raise
    except (ValueError, RecursionError):
        raise CLIError(f"Invalid {syntax.upper()} trigger document syntax.", exit_code=2) from None
    if not isinstance(raw, dict):
        raise CLIError("Trigger document root must be one object.", exit_code=2)
    try:
        return TriggerDocument.model_validate(raw)
    except ValidationError as exc:
        errors = []
        for error in exc.errors(include_url=False, include_input=False)[:6]:
            location = error["loc"]
            if error["type"] == "extra_forbidden" and location:
                # An unknown object's final loc component is its authored key,
                # not a trusted schema name. Keep only its known parent path.
                location = location[:-1]
            path = ".".join(str(part) for part in location) or "document"
            message = (
                "mode must be one of: start_job, run_command, callback"
                if error["type"] == "union_tag_invalid"
                else error["msg"]
            )
            errors.append(f"{path}: {message}")
        suffix = "; ".join(errors)
        if len(exc.errors()) > 6:
            suffix += "; additional validation errors omitted"
        raise CLIError(f"Invalid trigger document. {suffix}", exit_code=2) from None


def read_trigger_document(
    file: str,
    syntax: str | None = None,
    *,
    stdin: BinaryIO | None = None,
) -> TriggerDocument:
    """Read at most 1 MiB, rejecting file and syntax failures before any API call."""
    if file == "-":
        if syntax not in {"json", "yaml"}:
            raise CLIError("Standard input requires --format json or --format yaml.", exit_code=2)
        stream = stdin if stdin is not None else sys.stdin.buffer
        try:
            content = stream.read(MAX_DOCUMENT_BYTES + 1)
        except (OSError, ValueError):
            raise CLIError("Could not read the trigger document from standard input.", exit_code=2) from None
    else:
        extension_syntax = _DOCUMENT_SUFFIXES.get(Path(file).suffix.lower())
        if extension_syntax is None:
            raise CLIError("Trigger document file must end in .json, .yaml, or .yml.", exit_code=2)
        if syntax is not None and syntax != extension_syntax:
            raise CLIError("--format must match the trigger document file extension.", exit_code=2)
        try:
            with Path(file).open("rb") as source:
                content = source.read(MAX_DOCUMENT_BYTES + 1)
        except (OSError, ValueError):
            raise CLIError("Could not read the trigger document file.", exit_code=2) from None
    if len(content) > MAX_DOCUMENT_BYTES:
        raise CLIError("Trigger document exceeds the 1 MiB size limit.", exit_code=2)
    return parse_trigger_document(content, extension_syntax if file != "-" else syntax)


def canonical_pipeline(
    pipeline: PipelineDocument | dict[str, Any], *, response: bool = False
) -> dict[str, Any]:
    """Return JSON-compatible canonical pipeline state without derived machine."""
    raw = copy.deepcopy(pipeline if isinstance(pipeline, dict) else pipeline.model_dump(mode="json"))
    if response and isinstance(raw, dict):
        outputs = raw.get("outputs")
        if isinstance(outputs, dict):
            job_spec = outputs.get("job_spec")
            if isinstance(job_spec, dict):
                job_spec.pop("machine", None)
    try:
        parsed = raw if isinstance(raw, PipelineDocument) else PipelineDocument.model_validate(raw)
    except ValidationError:
        if response:
            raise CLIError("Server returned a trigger pipeline outside the expected API format.") from None
        raise CLIError("Invalid trigger pipeline.", exit_code=2) from None
    result = parsed.model_dump(mode="json", exclude_none=True)
    outputs = result["outputs"]
    job_spec = outputs.get("job_spec")
    if job_spec is not None:
        # Empty, irrelevant sibling fields are absent in API responses.
        if job_spec["source"] == "path":
            job_spec.pop("template", None)
        else:
            job_spec.pop("path", None)
    return result


def canonical_scheduler_account(accounts: list[str], selected: str) -> str:
    """Match core's one-leading-c_ Account normalization and collision rules."""
    mapping: dict[str, str] = {}
    for raw in accounts:
        canonical = raw[2:] if raw.startswith("c_") else raw
        if not canonical or len(canonical) > 255 or any(character.isspace() for character in canonical):
            raise CLIError("The selected Account is unavailable or ambiguous for this Username.", exit_code=2)
        previous = mapping.get(canonical)
        if previous is not None and previous != raw:
            raise CLIError("The selected Account is unavailable or ambiguous for this Username.", exit_code=2)
        mapping[canonical] = raw
    matches = {selected} if selected in mapping else set()
    matches.update(canonical for canonical, raw in mapping.items() if raw == selected)
    if len(matches) != 1:
        raise CLIError("The requested Account is absent or ambiguous for this Username.", exit_code=2)
    return matches.pop()


def resolve_document_binding(
    document: TriggerDocument,
    credentials: list[SfapiTokenMetadata],
) -> tuple[UUID | None, str | None]:
    if document.sfapi_username is None:
        return None, None
    matches = [item for item in credentials if item.sfapi_username == document.sfapi_username]
    if len(matches) != 1:
        reason = "ambiguous" if matches else "missing or inaccessible"
        raise CLIError(f"SFAPI Username is {reason}; exactly one accessible match is required.", exit_code=2)
    account = document.sfapi_account
    if account is not None:
        account = canonical_scheduler_account(matches[0].accounts, account)
    return matches[0].token_ref, account


def resolve_export_binding(
    trigger: Trigger,
    credentials: list[SfapiTokenMetadata],
) -> tuple[str | None, str | None]:
    if trigger.sfapi_token_ref is None:
        if trigger.sfapi_account is not None:
            raise CLIError("Trigger has an Account without a credential binding and cannot be exported.")
        return None, None
    matches = [item for item in credentials if item.token_ref == trigger.sfapi_token_ref]
    if len(matches) != 1:
        reason = "ambiguous" if matches else "missing or inaccessible"
        raise CLIError(
            f"The trigger's SFAPI credential metadata is {reason}; cannot export an editable document."
        )
    account = trigger.sfapi_account
    if account is not None:
        account = canonical_scheduler_account(matches[0].accounts, account)
    return matches[0].sfapi_username, account


def desired_state(
    document: TriggerDocument,
    token_ref: UUID | None,
    account: str | None,
) -> dict[str, Any]:
    """Canonical full mutable state shared by PATCH and no-op comparison."""
    return {
        "name": document.name,
        "version": document.version,
        "enabled": document.enabled,
        "machine": document.machine,
        "sfapi_token_ref": str(token_ref) if token_ref is not None else None,
        "sfapi_account": account,
        "pipeline": canonical_pipeline(document.pipeline),
    }


def current_state(trigger: Trigger) -> dict[str, Any]:
    return {
        "name": trigger.name,
        "version": trigger.version,
        "enabled": trigger.enabled,
        "machine": trigger.machine,
        "sfapi_token_ref": str(trigger.sfapi_token_ref) if trigger.sfapi_token_ref is not None else None,
        "sfapi_account": trigger.sfapi_account,
        "pipeline": canonical_pipeline(trigger.pipeline, response=True),
    }


def create_payload(
    document: TriggerDocument,
    token_ref: UUID | None,
    account: str | None,
) -> dict[str, Any]:
    """The user API accepts the exact Project name as its transport 'group'."""
    return {"group": document.project, **desired_state(document, token_ref, account)}


def export_document(
    trigger: Trigger,
    project: str,
    credentials: list[SfapiTokenMetadata],
) -> TriggerDocument:
    username, account = resolve_export_binding(trigger, credentials)
    return TriggerDocument.model_validate(
        {
            "name": trigger.name,
            "project": project,
            "version": trigger.version,
            "enabled": trigger.enabled,
            "machine": trigger.machine,
            "sfapi_username": username,
            "sfapi_account": account,
            "pipeline": canonical_pipeline(trigger.pipeline, response=True),
        }
    )


def dump_editable_yaml(document: TriggerDocument) -> str:
    """Emit exactly one editable document, with no managed fields or aliases."""
    body = document.model_dump(mode="json", exclude_none=True)
    return yaml.dump(
        body,
        Dumper=_EditableYAML,
        allow_unicode=True,
        default_flow_style=False,
        sort_keys=False,
        width=100,
    )


def exact_name_candidates(client: EBSClient, name: str) -> list[Trigger]:
    """One bounded apply lookup; never overlook duplicates beyond that page."""
    page = client.list_triggers(name=name, limit=NAME_LOOKUP_LIMIT, offset=0)
    if page.total > len(page.items):
        raise CLIError(
            "Too many triggers resemble the requested name to inspect in one bounded page. "
            "Operation cancelled without guessing an identity.",
            exit_code=2,
        )
    return [trigger for trigger in page.items if trigger.name == name]
