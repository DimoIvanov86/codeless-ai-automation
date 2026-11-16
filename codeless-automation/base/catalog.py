"""Optional element catalog (app/catalog.md) and element captions, for both platforms.

A catalog line looks like "- `FIELD` (kind) `the_id` — description". The MCP tools try catalog ids after a missed
tap and use descriptions to caption unlabeled icons. Without the file, lookups find nothing and captions are built
from the label or the id. It is never an allow-list.
"""
import functools
import re

from ai_config import APP_DIR

_MD = APP_DIR / "catalog.md"
_LINE = re.compile(r"-\s*`([^`]+)`\s*\((\w+)\)\s*`([^`]+)`(?:\s*—\s*(.*))?")


@functools.lru_cache(maxsize=1)
def _entries():
    """[(id, description, FIELD)] from app/catalog.md; empty when the file is absent."""
    out = []
    try:
        for line in _MD.read_text(errors="ignore").splitlines():
            m = _LINE.match(line.strip())
            if m:
                out.append((m.group(3), (m.group(4) or "").strip(), m.group(1)))
    except OSError:      # no catalog: nothing to look up
        pass
    return out


@functools.lru_cache(maxsize=1)
def _by_id():
    """{lower-id: description}; the first entry that describes an id wins."""
    d = {}
    for ident, desc, _field in _entries():
        if desc and ident.lower() not in d:
            d[ident.lower()] = desc
    return d


def lookup(query, limit=6):
    """Known ids whose id, description or field name contains `query` (case-insensitive), exact id first."""
    q = (query or "").lower().strip()
    if not q:
        return []
    exact, sub = [], []
    for ident, desc, field in _entries():
        il = ident.lower()
        if il == q:
            exact.append(ident)
        elif q in il or q in desc.lower() or q in field.replace("_", " ").lower():
            sub.append(ident)
    ids = []
    for i in exact + sub:
        if i not in ids:
            ids.append(i)
        if len(ids) >= limit:
            break
    return ids


def caption(label, ident, etype=""):
    """The visible label, else the catalog description of a known id, else words built from the id
    ('btn_save_draft' -> 'btn save draft'), else the element type."""
    label = (label or "").strip()
    # An icon-font glyph (a private-use character) is not readable text; caption it from the catalog or the id.
    if label and all(0xE000 <= ord(c) <= 0xF8FF for c in label):
        label = ""
    if label:
        return label
    known = _by_id().get((ident or "").lower())
    if known:
        return known
    # Words of two or more letters; fragments with digits are generated ids and read as noise.
    toks = re.split(r"[._\-/ ]+|(?<=[a-z])(?=[A-Z])", ident or "")
    cap = " ".join(dict.fromkeys(t.lower() for t in toks if len(t) >= 2 and not any(c.isdigit() for c in t)))
    et = (etype or "").lower()
    if et and et not in cap:
        cap = (cap + " " + et).strip()
    return cap or et
