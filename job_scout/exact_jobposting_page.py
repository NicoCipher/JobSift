"""Strict bounded exact public JobPosting parsing for private Review only."""

import json
from html.parser import HTMLParser


def _unique_pairs(pairs):
    fields = {}
    for key, value in pairs:
        if key in fields:
            raise ValueError("ambiguous posting JSON-LD")
        fields[key] = value
    return fields


class _ExactPage(HTMLParser):
    """Require an unambiguous structured job, plus its explicit application route."""

    def __init__(self):
        super().__init__()
        self.chunk: list[str] | None = None
        self.jobs: list[dict] = []
        self.links: list[str] = []

    def handle_starttag(self, tag, attrs):
        attr = dict(attrs)
        if tag in {"a", "script"} and len(attr) != len(attrs):
            raise ValueError("ambiguous posting HTML attributes")
        if tag == "a" and isinstance(attr.get("href"), str):
            self.links.append(attr["href"])
        if tag == "script" and attr.get("type") == "application/ld+json":
            if self.chunk is not None:
                raise ValueError("ambiguous posting script")
            self.chunk = []

    def handle_data(self, data):
        if self.chunk is not None:
            self.chunk.append(data)

    def handle_endtag(self, tag):
        if tag == "script" and self.chunk is not None:
            payload, self.chunk = "".join(self.chunk), None
            result = json.loads(payload, object_pairs_hook=_unique_pairs)
            # Accept only the known direct JobPosting shape (including direct
            # list/graph items), but inspect *all* nested objects so a second
            # job in another shape cannot disappear behind a valid first one.
            stack = [(result, True)]
            while stack:
                detail, direct = stack.pop()
                if isinstance(detail, list):
                    stack.extend((item, direct) for item in detail)
                    continue
                if not isinstance(detail, dict):
                    continue
                declared_type = detail.get("@type")
                if "@type" in detail and not (
                    isinstance(declared_type, str)
                    or isinstance(declared_type, list) and all(isinstance(t, str) for t in declared_type)
                ):
                    raise ValueError("ambiguous posting JSON-LD type")
                types = declared_type if isinstance(declared_type, list) else [declared_type]
                is_job = any(
                    isinstance(t, str) and (
                        t == "JobPosting" or t.endswith(("/JobPosting", "#JobPosting", ":JobPosting"))
                    )
                    for t in types
                )
                if is_job:
                    if not direct or declared_type != "JobPosting":
                        raise ValueError("unsupported posting JobPosting syntax")
                    self.jobs.append(detail)
                for key, value in detail.items():
                    if isinstance(value, (dict, list)):
                        # A graph object/list can contain other nested entities;
                        # only direct graph arrays have the known supported shape.
                        stack.append((value, direct and key == "@graph" and isinstance(value, list)))
