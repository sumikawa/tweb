"""Conservative resource selection and bounded, semantic body probes."""

from __future__ import annotations

import hashlib
from urllib.parse import unquote, urlparse

from .css import StyleContext
from .dom import DocumentNode, ElementNode, TextNode


def resource_classification(target: str, *, initiator: str) -> str:
  if initiator == "beacon":
    return "beacon"
  path = unquote(urlparse(target).path).lower()
  segments = set(path.strip("/").split("/"))
  # Ambiguous APIs/documents may carry the body, including analytics dashboards.
  if initiator != "script" and ("api" in segments or path.endswith((".json", ".html", ".htm"))):
    return "content-candidate"
  if segments & {"telemetry", "beacon", "analytics"}:
    return "telemetry"
  # Scripts can have arbitrary URL suffixes; do not mistake a bundle for media.
  if initiator != "script":
    suffix = path.rsplit(".", 1)[-1]
    if suffix in {"png", "jpg", "jpeg", "gif", "webp", "avif", "ico"}:
      return "image"
    if suffix in {"mp4", "webm", "mp3", "ogg", "wav", "m3u8"}:
      return "media"
    if suffix in {"woff", "woff2", "ttf", "otf"}:
      return "font"
  return "content-candidate"


def diagnostic_url(target: str) -> str:
  """Retain the endpoint, never credentials, query values, or fragments."""
  parsed = urlparse(target)
  host = parsed.hostname or ""
  if ":" in host:
    host = f"[{host}]"
  if parsed.port is not None:
    host = f"{host}:{parsed.port}"
  return f"{parsed.scheme}://{host}{parsed.path}"


def body_signature(document: DocumentNode, styles: StyleContext) -> str | None:
  """Hash visible semantic content; uncertain/large/sparse bodies cannot stop work.

  Only explicit main/article regions qualify. The probe has a fixed traversal
  budget and never treats a truncated prefix as a stable complete body.
  """
  digest = hashlib.sha256()
  characters = 0
  blocks = 0
  count = 0
  pending = [(node, False) for node in reversed(document.children)]
  while pending:
    node, in_content = pending.pop()
    count += 1
    if count > 20_000:
      return None
    if isinstance(node, TextNode):
      if in_content:
        text = " ".join(node.text.split())
        characters += len(text)
        if characters > 200_000:
          return None
        digest.update(text.encode("utf-8"))
        digest.update(b"\0")
      continue
    if not isinstance(node, ElementNode):
      continue
    if node.tag in {"script", "style", "noscript", "template", "nav", "aside", "footer"}:
      continue
    if not styles.properties(node).visible:
      continue
    in_content = in_content or node.tag in {"main", "article"} or node.attrs.get("role") == "main"
    if in_content:
      if node.tag in {"p", "h1", "h2", "h3", "li"}:
        blocks += 1
      digest.update(node.tag.encode("utf-8"))
      for name in ("href", "value", "checked", "selected", "disabled", "aria-expanded"):
        value = node.attrs.get(name)
        if value is not None and len(value) > 200_000:
          return None
        digest.update(repr((name, value)).encode("utf-8"))
    pending.extend((child, in_content) for child in reversed(node.children))
  return digest.hexdigest() if characters >= 200 and blocks else None
