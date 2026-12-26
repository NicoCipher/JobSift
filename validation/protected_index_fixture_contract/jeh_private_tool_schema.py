"""Recipient-only bounded public tool contract metadata; no invocation or jobs.

Unsupported/oversized declarations are held. Descriptions, titles, examples,
string defaults, arbitrary patterns and all provider payload values are never
exported. Authenticated artifact provenance remains an external prerequisite.
"""
from __future__ import annotations

import hashlib
import hmac
import math
import os
import re
from dataclasses import dataclass

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives.asymmetric.x25519 import X25519PrivateKey
from cryptography.hazmat.primitives.ciphers.aead import AESGCM

from job_scout.private_link_report import (
    _b64, _canonical_x25519_public, _context, _derive, _json, _parse, _unb64,
    recipient_public_key, validate_private_report_recipient,
)

VERSION = "private-jeh-tool-schema-v1"
PURPOSE = "isolated-jeh-public-tool-contract-observation"
OPERATION = "standalone_tool_schema_only"
BRANCH = "refs/heads/diagnostic/jeh-feed-mcp-once-dec25"
ARTIFACT = "jeh-private-tool-schema.enc"
MAX_PAYLOAD = 16 * 1024
MAX_ENVELOPE = 24 * 1024
_MAX_NODES = 128
_NAME = re.compile(r"[A-Za-z_][A-Za-z0-9_-]{0,63}\Z", re.ASCII)
_HEX = re.compile(r"[0-9a-f]+\Z", re.ASCII)
_TYPES = {"object","array","string","number","integer","boolean","null"}
_NUMERIC = {"minimum","maximum","exclusiveMinimum","exclusiveMaximum","multipleOf"}
_LENGTHS = {"minLength","maxLength","minItems","maxItems","minProperties","maxProperties"}
_TEXT = {"title","description","examples","$comment"}
_ANNOTATIONS = {"readOnlyHint","destructiveHint","idempotentHint","openWorldHint"}
_DIALECT = {"https://json-schema.org/draft/2020-12/schema", "http://json-schema.org/draft-07/schema#", "https://json-schema.org/draft-07/schema#"}
_COMBINATORS = {"anyOf","oneOf","allOf"}
_LOCAL_REF = re.compile(r"#/(?:\$defs|definitions)/[A-Za-z_][A-Za-z0-9_-]{0,63}\Z", re.ASCII)
_FORMATS = {"uri","uri-reference","date","date-time","time","email","uuid","hostname","ipv4","ipv6","regex","duration"}


def require(value):
    if not value:
        raise ValueError("private JEH tool schema held")


def _hex(value, size):
    return type(value) is str and len(value)==size and _HEX.fullmatch(value) is not None


def _kind(value):
    kinds={str:"string",int:"integer",float:"number",bool:"boolean",type(None):"null"}
    return kinds.get(type(value))


def _num(value):
    return type(value) in {int,float} and -10**12 <= value <= 10**12 and (type(value) is int or math.isfinite(value))


def _project(value, budget, depth=0):
    require(type(value) is dict and depth <= 5 and budget[0] < _MAX_NODES)
    budget[0]+=1
    allowed={"type","properties","required","additionalProperties","items","default","enum","format","$schema","$ref","$defs","definitions"} | _COMBINATORS | _NUMERIC | _LENGTHS | _TEXT
    require(set(value) <= allowed)
    kind=value.get("type")
    if "type" in value:
        require(type(kind) is str and kind in _TYPES or type(kind) is list and 1<=len(kind)<=2
                and all(type(k) is str and k in _TYPES for k in kind) and len(set(kind))==len(kind))
    else:
        require(bool(set(value)&(_COMBINATORS|{"$ref"})))
    result={"type":kind} if "type" in value else {}
    # Common nullable/union and local reference declarations are structural
    # metadata only. Never resolve a reference, remote or local.
    for key in _COMBINATORS & set(value):
        choices=value[key]
        require(type(choices) is list and 1<=len(choices)<=8)
        result[key]=[_project(child,budget,depth+1) for child in choices]
    if "$ref" in value:
        require(type(value["$ref"]) is str and _LOCAL_REF.fullmatch(value["$ref"]))
        result["$ref"]=value["$ref"]
    for key in {"$defs","definitions"} & set(value):
        definitions=value[key]
        require(type(definitions) is dict and len(definitions)<=32 and all(type(k) is str and _NAME.fullmatch(k) for k in definitions))
        result[key]={k:_project(v,budget,depth+1) for k,v in definitions.items()}
    # Metadata texts are deliberately discarded, never interpreted or emitted.
    if "$schema" in value:
        require(type(value["$schema"]) is str and value["$schema"] in _DIALECT)
        result["$schema"]=value["$schema"]
    if "format" in value:
        require(type(value["format"]) is str and value["format"] in _FORMATS)
        result["format"]=value["format"]
    if "properties" in value or "required" in value or "additionalProperties" in value:
        require(kind=="object" or type(kind) is list and "object" in kind)
        props=value.get("properties",{})
        required=value.get("required",[])
        require(type(props) is dict and len(props)<=64 and all(type(k) is str and _NAME.fullmatch(k) for k in props)
                and type(required) is list and all(type(k) is str and k in props for k in required)
                and len(set(required))==len(required))
        if "properties" in value: result["properties"]={k:_project(v,budget,depth+1) for k,v in props.items()}
        if "required" in value: result["required"]=required
        if "additionalProperties" in value:
            require(type(value["additionalProperties"]) is bool)
            result["additionalProperties"]=value["additionalProperties"]
    if "items" in value:
        require(kind=="array" or type(kind) is list and "array" in kind)
        result["items"]=_project(value["items"],budget,depth+1)
    for key in _NUMERIC & set(value):
        require(_num(value[key]))
        result[key]=value[key]
    for key in _LENGTHS & set(value):
        require(type(value[key]) is int and 0<=value[key]<=10**9)
        result[key]=value[key]
    if "default" in value:
        default=value["default"]
        require(_kind(default) is not None and (_kind(default) not in {"integer","number"} or _num(default)))
        # Only bounded numeric/boolean/null defaults are metadata values. A
        # string default is recorded by type and presence, never its content.
        result["default_type"]=_kind(default)
        if type(default) is not str: result["default_value"]=default
    if "enum" in value:
        enum=value["enum"]
        require(type(enum) is list and 1<=len(enum)<=32 and all(_kind(v) is not None for v in enum)
                and all(_kind(v) not in {"integer","number"} or _num(v) for v in enum))
        result["enum_types"]=[_kind(v) for v in enum]
        # No arbitrary string enum labels retained: only exact scalar numeric
        # or Boolean bounds when all members are non-string.
        if all(type(v) is not str for v in enum): result["enum_values"]=enum
    return result


def project_tools(response):
    require(type(response) is dict and set(response)=={"tools"} and type(response["tools"]) is list
            and 1<=len(response["tools"])<=64)
    result={}
    names=[]
    budget=[0]
    for tool in response["tools"]:
        require(type(tool) is dict and type(tool.get("name")) is str and 1<=len(tool["name"])<=200)
        name=tool["name"]
        names.append(name)
        if name not in {"search_jobs","get_job"}: continue
        require(name not in result and "inputSchema" in tool)
        item={"inputSchema":_project(tool["inputSchema"],budget)}
        if "outputSchema" in tool: item["outputSchema"]=_project(tool["outputSchema"],budget)
        if "annotations" in tool:
            ann=tool["annotations"]
            require(type(ann) is dict)
            item["annotations"]={key:ann[key] for key in _ANNOTATIONS if key in ann}
            require(all(type(v) is bool for v in item["annotations"].values()))
        result[name]=item
    require(len(set(names))==len(names) and set(result)=={"search_jobs","get_job"})
    payload={"tools":result,"search_requests":0,"get_job_requests":0,"employer_requests":0,"delivery_authorized":False}
    require(len(_json(payload))<=MAX_PAYLOAD)
    return payload


@dataclass(frozen=True)
class Context:
    run_id:int
    attempt:int
    branch:str
    head_sha:str


@dataclass(frozen=True)
class IndependentPin:
    context:Context
    artifact:str
    envelope_sha256:str


def _binding(context):
    require(type(context) is Context and type(context.attempt) is int and context.attempt==1
            and context.branch==BRANCH and _hex(context.head_sha,40) and context.head_sha!="0"*40)
    return {**_context(context.run_id,context.attempt),"version":VERSION,"purpose":PURPOSE,
            "operation":OPERATION,"source":"jobseveryhour","branch":context.branch,"head_sha":context.head_sha}


def validate_recipient(recipient, context):
    _binding(context)
    validate_private_report_recipient(recipient,run_id=context.run_id,attempt=context.attempt)


def seal_tools(recipient,response,*,context):
    try:
        validate_recipient(recipient,context)
        plain=_json(project_tools(response))
        public=_canonical_x25519_public(_unb64(recipient,minimum=32,maximum=32))
        ephemeral=X25519PrivateKey.generate()
        nonce=os.urandom(12)
        header={**_binding(context),"recipient":recipient,"ephemeral":recipient_public_key(ephemeral),"nonce":_b64(nonce)}
        aad=_json(header)
        body=AESGCM(_derive(ephemeral,public,aad)).encrypt(nonce,plain,aad)
        envelope=_json({**header,"ciphertext":_b64(body)})
        require(len(envelope)<=MAX_ENVELOPE)
        return envelope
    except (InvalidTag,ValueError,TypeError,KeyError,UnicodeError,OverflowError,RecursionError):
        raise ValueError("private JEH tool schema held") from None


def _deproject(value,depth=0):
    # Reconstruct only a synthetic shape to validate receiver-side metadata.
    # Missing string content is represented by a dummy of the same JSON type,
    # never interpreted as an actual provider default or enum label.
    require(type(value) is dict and depth<=5)
    base={k:v for k,v in value.items() if k not in {"default_type","default_value","enum_types","enum_values","properties","items","$defs","definitions"}|_COMBINATORS}
    placeholder={"string":"","number":0.0,"integer":0,"boolean":False,"null":None}
    if "properties" in value:
        require(type(value["properties"]) is dict)
        base["properties"]={k:_deproject(v,depth+1) for k,v in value["properties"].items()}
    if "items" in value: base["items"]=_deproject(value["items"],depth+1)
    for key in _COMBINATORS & set(value):
        require(type(value[key]) is list)
        base[key]=[_deproject(child,depth+1) for child in value[key]]
    for key in {"$defs","definitions"} & set(value):
        require(type(value[key]) is dict)
        base[key]={k:_deproject(v,depth+1) for k,v in value[key].items()}
    if "default_type" in value:
        kind=value["default_type"]
        require(type(kind) is str and kind in placeholder and ("default_value" in value)==(kind!="string"))
        base["default"]=value.get("default_value",placeholder[kind])
        require(_kind(base["default"])==kind)
    else: require("default_value" not in value)
    if "enum_types" in value:
        kinds=value["enum_types"]
        require(type(kinds) is list and all(type(k) is str and k in placeholder for k in kinds)
                and ("enum_values" in value)==("string" not in kinds))
        base["enum"]=value.get("enum_values",[placeholder[k] for k in kinds])
        require(type(base["enum"]) is list and [_kind(v) for v in base["enum"]]==kinds)
    else: require("enum_values" not in value)
    return base


def _verify_projection(value):
    require(type(value) is dict and set(value)=={"tools","search_requests","get_job_requests","employer_requests","delivery_authorized"}
            and type(value["tools"]) is dict and set(value["tools"])=={"search_jobs","get_job"})
    tools=[]
    for name,item in value["tools"].items():
        require(type(item) is dict and "inputSchema" in item and set(item)<={"inputSchema","outputSchema","annotations"})
        tool={"name":name,"inputSchema":_deproject(item["inputSchema"])}
        if "outputSchema" in item: tool["outputSchema"]=_deproject(item["outputSchema"])
        if "annotations" in item: tool["annotations"]=item["annotations"]
        tools.append(tool)
    require(_json(project_tools({"tools":tools}))==_json(value))


def open_tools(private_key,envelope,*,independently_authenticated_pin):
    """Return only authenticated declaration metadata; never executable authority."""
    try:
        pin=independently_authenticated_pin
        require(type(pin) is IndependentPin and pin.artifact==ARTIFACT and _hex(pin.envelope_sha256,64)
                and type(envelope) is bytes and 1<=len(envelope)<=MAX_ENVELOPE)
        expected=_binding(pin.context)
        require(hmac.compare_digest(hashlib.sha256(envelope).hexdigest(),pin.envelope_sha256))
        body=_parse(envelope,MAX_ENVELOPE)
        header=set(expected)|{"recipient","ephemeral","nonce"}
        require(set(body)==header|{"ciphertext"} and all(type(body[k]) is type(v) and body[k]==v for k,v in expected.items()))
        recipient=recipient_public_key(private_key)
        require(type(body["recipient"]) is str and hmac.compare_digest(body["recipient"],recipient))
        peer=_canonical_x25519_public(_unb64(body["ephemeral"],minimum=32,maximum=32))
        nonce=_unb64(body["nonce"],minimum=12,maximum=12)
        ciphertext=_unb64(body["ciphertext"],minimum=16,maximum=MAX_PAYLOAD+16)
        aad=_json({name:body[name] for name in header})
        plain=AESGCM(_derive(private_key,peer,aad)).decrypt(nonce,ciphertext,aad)
        decoded=_parse(plain,MAX_PAYLOAD)
        require(set(decoded)=={"tools","search_requests","get_job_requests","employer_requests","delivery_authorized"}
                and type(decoded["tools"]) is dict and set(decoded["tools"])=={"search_jobs","get_job"}
                and all(type(decoded[k]) is int and decoded[k]==0 for k in ("search_requests","get_job_requests","employer_requests"))
                and decoded["delivery_authorized"] is False)
        _verify_projection(decoded)
        return decoded
    except (InvalidTag,ValueError,TypeError,KeyError,UnicodeError,OverflowError,RecursionError):
        raise ValueError("private JEH tool schema held") from None
