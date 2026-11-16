#!/usr/bin/env python3
"""Android device driver over the Appium UiAutomator2 server APK (plain HTTP through `adb forward`).

The UiAutomator2 server only offers raw find/click/source, so resolving, tapping, typing and the permission gate
live here, shared by the Android MCP backend and replay. Every method answers in the iOS server's dict shape
(`ok`, `found`, `id`, `label`, `value`, `selected`, `elementType`, ...). Coordinates are device pixels.

    python3 android/android_device.py session   # (re)create the server session (android_up.sh)
    python3 android/android_device.py smoke     # one /source read, prints the packages on screen"""
import base64
import hashlib
import json
import os
import re
import subprocess
import sys
import time
import urllib.error
import urllib.request
import xml.etree.ElementTree as ET
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "base"))   # ai_config, when run as a script
from ai_config import platform_profile, DEVICE_ERRORS  # noqa: E402  the app profile (app/app.json)

_PROFILE = platform_profile("android")
APP_PACKAGE = os.environ.get("CL_BUNDLE_ID") or _PROFILE.get("package", "")
APP_ACTIVITY = os.environ.get("CL_APP_ACTIVITY") or _PROFILE.get("activity", "")
ELEMENT_KEY = "element-6066-11e4-a52e-4f735466cecf"
STALE_ERRORS = ("stale element reference", "no such element")   # W3C: the click never reached the app


def touch_answer(ok, **fields):
    """A touch's answer. A refused touch may still have landed, so it is CLICK_FAILED, which no caller repeats."""
    answer = {"ok": ok, **fields}
    if not ok:
        answer.update(error="CLICK_FAILED", note="the server refused the touch")
    return answer


# Appium's search and element click are more reliable than coordinate taps; the /source resolver handles only what
# that search cannot express. Every attribute the driver reads comes back with each search.
APPIUM_ATTRIBUTES = ("resource-id", "class", "content-desc", "checked", "checkable", "selected", "enabled",
                     "clickable", "password", "displayed", "hint", "package")
SESSION_CAPS = {
    # Waiting for idle and for click acknowledgement keeps taps off screens still sliding in (slower, but stable).
    "appium:waitForIdleTimeout": 400,
    "appium:waitForSelectorTimeout": 0,
    "appium:actionAcknowledgmentTimeout": 3000,
    "appium:shutdownOnPowerDisconnect": False,
    "appium:enableMultiWindows": True,
    "appium:shouldUseCompactResponses": False,
    "appium:elementResponseAttributes": "name,text,rect," + ",".join(f"attribute/{a}" for a in APPIUM_ATTRIBUTES),
}

# The permission controller's package differs by vendor; its resource ids do not.
PERMISSION_ID_PREFIX = "com.android.permissioncontroller:id/"
# Bars drawn over lists (app.json android.covering_bar_ids): a row under one looks on screen, but a tap hits the bar.
COVERING_BAR_IDS = tuple(_PROFILE.get("covering_bar_ids") or ())
# Id prefixes of the bars' own controls, which their bar never covers.
BAR_PART_PREFIXES = COVERING_BAR_IDS + tuple(_PROFILE.get("covering_bar_part_prefixes") or ())
# Only a permission dialog whose message matches one of these is accepted; any other is reported, never tapped.
PERMISSION_MARKERS = ("record audio", "take pictures and record video", "location", "send you notifications",
                      "photos and videos", "access photos", "music and audio")
# Affirmative buttons, most-preferred first.
ALLOW_BUTTON_IDS = ("permission_allow_foreground_only_button", "permission_allow_button",
                    "permission_allow_all_button", "permission_allow_one_time_button")

# System bars, launcher gesture layer and keyboards: present in every multi-window tree, never the screen under test.
CHROME_PACKAGES = {
    "com.android.systemui",
    "com.android.launcher3",                      # AOSP launcher
    "com.google.android.apps.nexuslauncher",      # Pixel launcher
    "com.sec.android.app.launcher",               # Samsung launcher
    "com.google.android.inputmethod.latin",       # Gboard
    "com.samsung.android.honeyboard",             # Samsung keyboard
    "com.touchtype.swiftkey",                     # SwiftKey
}

# Ids a reusable input component gives every text field (app.json android.shared_field_ids); they name no field.
SHARED_COMPONENT_IDS = set(_PROFILE.get("shared_field_ids") or ())
# The system bars: a coordinate tap there acts on the phone, not the app.
SYSTEM_BAR_IDS = ("com.android.systemui:id/status_bar", "com.android.systemui:id/navigation_bar_frame")

RETURN_KEY_WORDS = {"return", "next", "go", "done", "search", "send", "join", "enter"}   # as the iOS server
KEYCODE_BACK = 4
KEYCODE_ENTER = 66

# The iOS element-type words specs and journals use, mapped to Android classes.
_TYPE_CLASSES = {
    "button": ("Button", "ImageButton"),
    "statictext": ("TextView",), "text": ("TextView",),
    "textfield": ("EditText", "AutoCompleteTextView"), "securetextfield": ("EditText",),
    "searchfield": ("EditText", "AutoCompleteTextView"), "textview": ("EditText",),
    "image": ("ImageView",),
    "switch": ("Switch", "SwitchCompat", "ToggleButton", "CheckBox"), "toggle": ("Switch", "ToggleButton"),
    "checkbox": ("CheckBox",),
    "slider": ("SeekBar",), "seekbar": ("SeekBar",),
    "cell": ("ViewGroup", "LinearLayout", "RelativeLayout", "FrameLayout"),
    "picker": ("NumberPicker",), "pickerwheel": ("NumberPicker",),
    "scrollview": ("ScrollView", "HorizontalScrollView", "RecyclerView", "ListView"),
}
_FIELD_CLASSES = ("EditText", "AutoCompleteTextView")
_BOUNDS = re.compile(r"\[(-?\d+),(-?\d+)\]\[(-?\d+),(-?\d+)\]")


def _short_id(resource_id):
    """'<package>:id/btn_next' -> 'btn_next'. Other packages keep their prefix, so a system id is
    never mistaken for one of the app's."""
    prefix = APP_PACKAGE + ":id/"
    return resource_id[len(prefix):] if resource_id.startswith(prefix) else resource_id


class Node:
    """One element of a /source tree: `label` is its text (else content-desc), `value` what a field holds."""

    __slots__ = ("cls", "package", "rid", "id", "text", "desc", "hint_showing", "checkable", "checked",
                 "selected", "enabled", "clickable", "focused", "password", "displayed",
                 "bounds", "parent", "children", "order")

    def __init__(self, a, parent, order):
        self.cls = a.get("class", "")
        self.package = a.get("package", "")
        self.rid = a.get("resource-id", "")
        self.id = _short_id(self.rid)
        self.text = a.get("text", "")
        self.desc = a.get("content-desc", "")
        self.hint_showing = a.get("showing-hint") == "true"
        self.checkable = a.get("checkable") == "true"
        self.checked = a.get("checked") == "true"
        self.selected = a.get("selected") == "true"
        self.enabled = a.get("enabled") == "true"
        self.clickable = a.get("clickable") == "true"
        self.focused = a.get("focused") == "true"
        self.password = a.get("password") == "true"
        self.displayed = a.get("displayed", "true") == "true"
        m = _BOUNDS.match(a.get("bounds", ""))
        self.bounds = tuple(int(v) for v in m.groups()) if m else (0, 0, 0, 0)
        self.parent = parent
        self.children = []
        self.order = order

    @property
    def short_class(self):
        return self.cls.rsplit(".", 1)[-1]

    @property
    def is_field(self):
        return self.short_class.endswith(_FIELD_CLASSES)

    @property
    def label(self):
        if self.is_field:
            return self.desc or (self.text if self.hint_showing else "")
        return self.text or self.desc

    @property
    def value(self):
        if self.is_field:
            return "" if self.hint_showing else self.text
        return self.text if self.short_class == "SeekBar" else ""

    @property
    def hint(self):
        return self.text if self.is_field and self.hint_showing else ""

    @property
    def state(self):
        """On/off. A switch or checkbox carries it in `checked`; a tab or chip in `selected`."""
        return self.checked if self.checkable else self.selected

    def center_of(self, box):
        return (box[0] + box[2]) // 2, (box[1] + box[3]) // 2

    def has_type(self, wanted):
        if not wanted or wanted.lower() in ("any", ""):
            return True
        classes = _TYPE_CLASSES.get(wanted.lower(), (wanted,))
        if wanted.lower() == "button" and self.clickable and not self.children and self.text:
            return True       # a clickable TextView acting as a button ('Not now', 'OK' on an app's own modals)
        return self.short_class.endswith(classes)

    def words(self):
        return [w for w in (self.id, self.rid, self.desc, self.text) if w]

    def subtree(self):
        stack = [self]
        while stack:
            n = stack.pop()
            yield n
            stack.extend(reversed(n.children))


class Screen:
    """A parsed /source tree plus the screen size, with the reads every route needs."""

    def __init__(self, xml, width, height):
        self.width, self.height = width, height
        self.nodes = []
        try:
            root = ET.fromstring(xml.encode("utf-8"))
        except ET.ParseError as e:     # the same failure as an unreadable /source, so every guard handles it
            raise RuntimeError(f"/source is not XML: {e}") from e
        self._walk(root, None)

    def _walk(self, el, parent):
        node = None
        if el.tag != "hierarchy":
            node = Node(el.attrib, parent, len(self.nodes))
            self.nodes.append(node)
            if parent is not None:
                parent.children.append(node)
        for child in el:
            self._walk(child, node)

    def packages(self):
        return {n.package for n in self.nodes} - CHROME_PACKAGES - {""}

    def in_package(self, package):
        return [n for n in self.nodes if n.package == package]

    def visible_part(self, node, behind_bars=False):
        """The tappable part of a node (clipped to the screen and above covering bars), or None."""
        x1, y1, x2, y2 = node.bounds
        vx1, vy1, vx2, vy2 = max(x1, 0), max(y1, 0), min(x2, self.width), min(y2, self.height)
        bars = [] if behind_bars else self.covering_bars()
        if not any(self._inside(node, bar) for bar in bars):      # a bar is never hidden by another bar
            for bar in bars:
                # a dialog is another window drawn above the bars
                if bar.bounds[1] < vy2 and bar.bounds[3] > vy1 and self._window(node) is self._window(bar):
                    vy2 = min(vy2, bar.bounds[1])
        if vx2 - vx1 < 8 or vy2 - vy1 < 8 or not node.displayed:
            return None
        return vx1, vy1, vx2, vy2

    def covering_bars(self):
        """The covering bars when they are on screen, in the lower half (where they cover lists).
        Found once per Screen: visible_part asks for every node."""
        if not hasattr(self, "_bars_found"):
            self._bars_found = [n for n in self.nodes if n.id in COVERING_BAR_IDS and n.displayed
                                and n.bounds[1] > self.height // 2 and n.bounds[3] > n.bounds[1]]
        return self._bars_found

    @staticmethod
    def _window(node):
        while node.parent is not None:
            node = node.parent
        return node

    @staticmethod
    def _inside(node, container):
        while node is not None:
            if node is container:
                return True
            node = node.parent
        return False

    def visible_outermost(self, group):
        """The visible members of `group`, a control and its own labeled child counted once (the outermost) — the
        list the ambiguity refusal numbers for the agent, so an `index` means the same thing to both."""
        return self.outermost([n for n in group if self.visible_part(n)])

    @staticmethod
    def outermost(group):
        """`group` with every member that sits inside another member dropped."""
        ids = {id(n) for n in group}
        outer = []
        for n in group:
            a = n.parent
            while a is not None and id(a) not in ids:
                a = a.parent
            if a is None:
                outer.append(n)
        return outer

    def signature(self, package):
        """Hash of what the app shows, without geometry — a scroll or a 1-px animation is not a change; a new
        screen, a sheet or a flipped toggle is. The twin of the iOS server's screenSignature."""
        h = hashlib.sha1()
        count = 0
        for n in self.in_package(package):
            if n.displayed:
                count += 1
                h.update(f"{n.cls}|{n.rid}|{n.text}|{n.desc}|{n.checked}|{n.selected}|{n.enabled}\n".encode())
        return f"{count}:{h.hexdigest()[:12]}"

    def permission_dialog(self):
        """(message, allow_button_node) when a system permission dialog is up, else None."""
        by_id = {n.rid[len(PERMISSION_ID_PREFIX):]: n for n in self.nodes if n.rid.startswith(PERMISSION_ID_PREFIX)}
        if "permission_message" not in by_id and "grant_dialog" not in by_id:
            return None
        message = by_id["permission_message"].text if "permission_message" in by_id else ""
        allow = next((by_id[i] for i in ALLOW_BUTTON_IDS if i in by_id), None)
        return message, allow


def element_type_name(node):
    """The fingerprint `elementType`: the iOS word where one fits (so replay's label fallback and the switch
    checks read the same on both platforms), else the Android short class name."""
    sc = node.short_class
    if sc.endswith(_FIELD_CLASSES):
        return "secureTextField" if node.password else "textField"
    if sc.endswith(("Switch", "SwitchCompat", "ToggleButton", "CheckBox")):
        return "switch"
    if sc.endswith(("Button", "ImageButton")):
        return "button"
    if sc.endswith("TextView"):
        return "staticText"
    if sc.endswith("ImageView"):
        return "image"
    return sc


def node_payload(node, box):
    """What /find answers about one node — the iOS field names, with pixel geometry. `box` is its reachable part,
    None when it cannot be tapped."""
    x, y = node.center_of(box or node.bounds)
    return {"found": True, "determinate": True, "hittable": box is not None and node.enabled,
            "elementType": element_type_name(node), "selected": node.state, "value": node.value,
            "label": node.label, "id": node.id, "hint": node.hint, "x": x, "y": y,
            "w": node.bounds[2] - node.bounds[0], "h": node.bounds[3] - node.bounds[1]}


def _ui_literal(text):
    """`text` as a case-insensitive, literal UiAutomator regex inside a UiSelector string."""
    quoted = "\\Q" + text.replace("\\E", "\\E\\\\E\\Q") + "\\E"
    return quoted.replace('"', '\\"')


def node_from_element(value, order):
    """A Node built from one Appium search result (its `attribute/<name>` fields, `text` and `rect`)."""
    a = {}
    for name in APPIUM_ATTRIBUTES:
        v = value.get(f"attribute/{name}")
        if isinstance(v, bool):
            v = "true" if v else "false"     # the tree's spelling: str(True) would read as false
        if v is not None:      # a missing one keeps Node's default: never the text "None", never "" for `displayed`
            a[name] = str(v)
    a["text"] = value.get("text") or ""
    r = value.get("rect") or {}
    x, y = r.get("x", 0), r.get("y", 0)
    a["bounds"] = f"[{x},{y}][{x + r.get('width', 0)},{y + r.get('height', 0)}]"
    if a.get("hint") and a["text"] == a["hint"]:
        a["showing-hint"] = "true"
    return Node(a, None, order)


class AndroidDevice:
    """One phone, reached through its forwarded UiAutomator2 server. Stateless apart from the session id and
    the unexpected-alert note, so the MCP backend and replay can each hold their own instance."""

    def __init__(self, base_url=None, serial=None, package=APP_PACKAGE):
        self.base = (base_url or os.environ.get("CL_SERVER_URL") or "http://localhost:8300").rstrip("/")
        self.serial = serial or os.environ.get("CL_UDID", "").strip() or _only_serial()
        self.package = package              # the app queries point at; `launch(bundle)` re-points it
        self.port = self.base.rsplit(":", 1)[-1]
        self.session_file = Path(os.environ.get("TMPDIR", "/tmp")) / f"cl_android_server_{self.port}.session"
        self.unexpected_alert = ""
        self._size = None

    def _http(self, method, path, body=None, timeout=60):
        data = json.dumps(body).encode() if body is not None else None
        req = urllib.request.Request(self.base + path, data=data, method=method,
                                     headers={"Content-Type": "application/json"})
        try:
            with urllib.request.urlopen(req, timeout=timeout) as r:
                return r.status, json.loads(r.read() or b"{}")
        except urllib.error.HTTPError as e:
            try:
                return e.code, json.loads(e.read() or b"{}")
            except ValueError:
                return e.code, {}

    def _session_call(self, method, path, body=None, timeout=60):
        """A session-scoped call. An unknown session (the server restarted, or the phone was replugged) is
        re-created once — the server allows exactly one session and keeps no state we rely on."""
        status, payload = self._http(method, f"/session/{self.session_id()}{path}", body, timeout)
        error = (payload.get("value") or {}).get("error", "") if isinstance(payload.get("value"), dict) else ""
        if status == 404 and error == "invalid session id":
            self.new_session()
            status, payload = self._http(method, f"/session/{self.session_id()}{path}", body, timeout)
        return status, payload

    def session_id(self):
        try:
            return self.session_file.read_text().strip()
        except OSError:
            return self.new_session()

    def new_session(self):
        status, payload = self._http("POST", "/session", {"capabilities": {"firstMatch": [{}],
                                                                             "alwaysMatch": SESSION_CAPS}})
        sid = (payload.get("value") or {}).get("sessionId") if status == 200 else None
        if not sid:
            raise RuntimeError(f"UiAutomator2 server refused a session: HTTP {status} {payload}")
        self.session_file.write_text(sid)
        return sid

    def status_ok(self, timeout=3):
        try:
            with urllib.request.urlopen(self.base + "/status", timeout=timeout) as r:
                return r.status == 200
        except DEVICE_ERRORS:
            return False

    def adb(self, *args, timeout=60):
        try:
            r = subprocess.run(["adb", "-s", self.serial, *args], capture_output=True, text=True, timeout=timeout)
        except subprocess.TimeoutExpired as e:     # the callers' guards handle RuntimeError, as for /source
            raise RuntimeError(f"adb {' '.join(args)[:60]} timed out after {timeout} s") from e
        return (r.stdout + r.stderr).strip()

    def size(self):
        if self._size is None:
            _, payload = self._session_call("GET", "/window/current/size")
            v = payload.get("value") or {}
            self._size = (int(v.get("width") or 1080), int(v.get("height") or 2340))
        return self._size

    def screen(self):
        """The current /source tree. HTTP 500 (a transient 'mSealed' dump error) is retried, last on a new session."""
        status, payload = self._session_call("GET", "/source", timeout=30)
        for attempt in range(3):
            if status != 500:
                break
            time.sleep(1.0)
            if attempt == 2:
                self.new_session()
            status, payload = self._session_call("GET", "/source", timeout=30)
            # stderr: the MCP server speaks JSON-RPC on stdout
            print(f"    /source HTTP 500 retry {attempt + 1}/3{' (fresh session)' if attempt == 2 else ''} "
                  f"-> HTTP {status}", file=sys.stderr, flush=True)
        if status != 200:
            raise RuntimeError(f"/source failed: HTTP {status} {str(payload)[:200]}")
        w, h = self.size()
        return Screen(payload.get("value") or "<hierarchy/>", w, h)

    def screenshot_png(self):
        _, payload = self._session_call("GET", "/screenshot", timeout=30)
        return base64.b64decode(payload.get("value") or "")

    def app_running(self):
        return bool(self.adb("shell", "pidof", self.package))

    def _scope(self, screen, p):
        """Nodes a query may match: the app's window (or the `target` package's), narrowed to a container."""
        package = p.get("target") or self.package
        nodes = screen.in_package(package)
        container = p.get("container") or ""
        if container:
            box = next((n for n in nodes if container in (n.id, n.rid, n.desc, n.text)), None)
            if box is None:
                box = next((n for n in nodes if container.lower() in (n.desc.lower(), n.text.lower())), None)
            nodes = list(box.subtree())[1:] if box else []
        return nodes

    def resolve(self, screen, p):
        """The node a query names: exact match before substring, on-screen before off-screen; `index`, `contains`
        and a structural `type` + `container` pick work as on the iOS server."""
        q = str(p.get("query") or p.get("label") or p.get("id") or "")
        index = int(p.get("index") or 0)
        etype = p.get("type") or "any"
        nodes = [n for n in self._scope(screen, p) if n.has_type(etype)]
        if not q:
            if etype in ("any", "") or not p.get("container"):
                return None           # an unscoped structural query taps whatever comes first — refuse it
            return nodes[index] if index < len(nodes) else None
        ql = q.lower()
        if p.get("contains"):
            rows = self._rows_holding(nodes, ql)
            return rows[index] if index < len(rows) else None
        exact = [n for n in nodes if any(w.lower() == ql for w in n.words())]
        contains = [n for n in nodes if any(ql in w.lower() for w in n.words())]
        groups = [g for g in (exact, contains) if g]
        if not groups:
            return None
        if p.get("index") is not None:
            # number the visible matches first, as the agent saw them; rows past them answer OFF_SCREEN or COVERED
            group = next((g for g in groups if screen.visible_outermost(g)), groups[0])
            shown = screen.visible_outermost(group)
            ordered = shown + [n for n in screen.outermost(group) if n not in shown]
            return ordered[index] if index < len(ordered) else None
        group = groups[0]
        visible = [n for n in group if screen.visible_part(n)]
        return (visible or group)[0]

    @staticmethod
    def _rows_holding(nodes, text):
        """The clickable row around each node whose words contain `text` (lower-case), each row once, in tree order."""
        rows = []
        for n in nodes:
            if any(text in w.lower() for w in n.words()):
                row = n
                while row.parent is not None and not row.clickable:
                    row = row.parent
                if row not in rows:
                    rows.append(row)
        return rows

    def resolve_field(self, screen, p, strict=True):
        """A text-input node by id, hint, text or content-desc. A non-strict last attempt may take the one field whose
        kind (password or not) fits the name, never a guess between two."""
        q = str(p.get("query") or "")
        wanted = (p.get("type") or "").lower()
        if q.lower() in ("textfield", "securetextfield", "searchfield", "textview"):
            wanted, q = q.lower(), ""
        index = int(p.get("index") or 0)
        fields = [n for n in self._scope(screen, p) if n.is_field]
        if wanted == "securetextfield":
            fields = [n for n in fields if n.password]
        elif wanted in ("textfield", "searchfield"):
            fields = [n for n in fields if not n.password]
        if not q:
            return fields[index] if index < len(fields) else None
        ql = q.lower()
        for test in (lambda w: w.lower() == ql, lambda w: ql in w.lower()):
            hits = [n for n in fields if any(test(w) for w in (n.id, n.rid, n.desc, n.text))]
            if index < len(hits):
                return hits[index]
        if strict or index:
            return None
        passwordy = any(k in ql for k in ("pass", "secure", "pin"))
        kind = [n for n in fields if n.password == passwordy]
        return kind[0] if len(kind) == 1 else None

    def matches(self, p):
        """Every visible element a plain query could pick, a control and its labeled child counted once."""
        screen = self.screen()
        q = str(p.get("query") or "").lower()
        if not q:
            return []
        nodes = [n for n in self._scope(screen, p) if n.has_type(p.get("type") or "any") and screen.visible_part(n)]
        for test in (lambda w: w.lower() == q, lambda w: q in w.lower()):
            group = [n for n in nodes if any(test(w) for w in n.words())]
            if group:
                break
        return [node_payload(n, screen.visible_part(n)) for n in screen.visible_outermost(group)]

    def field_identity(self, p):
        """The field a type_text query resolves to, and how to name it unambiguously: its hint, and the nearest
        ancestor whose id belongs to this field alone (not the shared input component, not repeated on screen)."""
        screen = self.screen()
        node = self.resolve_field(screen, p) or self.resolve_field(screen, p, strict=False)
        if node is None:
            return None
        counts = {}
        for n in screen.in_package(node.package):
            counts[n.id] = counts.get(n.id, 0) + 1
        container, a = "", node.parent
        while a is not None:
            if a.id and a.id not in SHARED_COMPONENT_IDS and counts.get(a.id) == 1 and ":id/" not in a.id:
                container = a.id
                break
            a = a.parent
        return {"id": node.id, "hint": node.hint, "password": node.password, "container": container}

    def system_bar_at(self, x, y):
        """'status bar' / 'navigation bar' when the pixel (x, y) lies on one, else ''."""
        for n in self.screen().nodes:
            if n.rid in SYSTEM_BAR_IDS:
                x1, y1, x2, y2 = n.bounds
                if x1 <= x < x2 and y1 <= y < y2:
                    return "status bar" if n.rid.endswith("status_bar") else "navigation bar"
        return ""

    def visible_ids_at(self, x, y):
        """The ids of the app's visible elements whose bounds contain the pixel (x, y), outermost first."""
        screen = self.screen()
        return [n.id for n in screen.in_package(self.package)
                if n.id and screen.visible_part(n) and n.bounds[0] <= x < n.bounds[2] and n.bounds[1] <= y < n.bounds[3]]

    def permission(self, wait=2.0, screen=None):
        """Accept a recognised permission dialog; an unknown one is left up and reported as `unexpectedAlert`."""
        end = time.monotonic() + max(0.0, wait)
        while True:
            screen = screen or self.screen()
            dialog = screen.permission_dialog()
            if dialog or time.monotonic() >= end:
                break
            time.sleep(0.3)
            screen = None
        if not dialog:
            return {"ok": False, "button": ""}
        message, allow = dialog
        if not any(m in message.lower() for m in PERMISSION_MARKERS):
            self.unexpected_alert = message[:200] or "(permission dialog with no readable message)"
            return {"ok": False, "button": "", "unexpectedAlert": self.unexpected_alert}
        self.unexpected_alert = ""
        if allow is None:
            status, _ = self._session_call("POST", "/alert/accept", {})
            return {"ok": status == 200, "button": "accept", "message": message}
        x, y = allow.center_of(screen.visible_part(allow) or allow.bounds)
        tapped = self.tap_point(x, y)
        time.sleep(0.4)
        return {"ok": tapped, "button": allow.text or allow.id, "message": message}

    def drain_permissions(self, screen):
        """Clear every recognised permission dialog on `screen` before an action (the iOS drainAlerts).
        Returns the screen to act on — re-read when something was accepted."""
        for _ in range(3):
            if not screen.permission_dialog():
                return screen
            if not self.permission(wait=0, screen=screen).get("ok"):
                return screen            # unrecognised: left up and reported, never answered
            screen = self.screen()
        return screen

    def _send_gesture(self, body):
        """True when the server answered 200. A touch that got NO answer raises: it may have landed, so the caller
        must not send it again (the MCP backend answers CLICK_FAILED, the replay records a transient divergence)."""
        status, _ = self._session_call("POST", "/actions", body)
        return status == 200

    def tap_point(self, x, y):
        body = {"actions": [{"type": "pointer", "id": "finger1", "parameters": {"pointerType": "touch"},
                             "actions": [{"type": "pointerMove", "duration": 0, "x": int(x), "y": int(y)},
                                         {"type": "pointerDown", "button": 0},
                                         {"type": "pause", "duration": 50},
                                         {"type": "pointerUp", "button": 0}]}]}
        return self._send_gesture(body)

    def drag_points(self, x1, y1, x2, y2, duration=0.6):
        body = {"actions": [{"type": "pointer", "id": "finger1", "parameters": {"pointerType": "touch"},
                             "actions": [{"type": "pointerMove", "duration": 0, "x": int(x1), "y": int(y1)},
                                         {"type": "pointerDown", "button": 0},
                                         {"type": "pointerMove", "duration": int(duration * 1000),
                                          "x": int(x2), "y": int(y2)},
                                         {"type": "pointerUp", "button": 0}]}]}
        return self._send_gesture(body)

    def press_keycode(self, code):
        """True when the server answered 200; a press with no answer raises, like a touch (see _send_gesture)."""
        status, _ = self._session_call("POST", "/appium/device/press_keycode", {"keycode": code})
        return status == 200

    def keyboard_shown(self):
        return "mInputShown=true" in self.adb("shell", "dumpsys", "input_method")

    def keyboard_top(self):
        """The y where the on-screen keyboard starts, or None. The keyboard is another window and absent from
        /source; its touchable region is in `dumpsys window InputMethod`."""
        if not self.keyboard_shown():
            return None
        m = re.search(r"touchable region=SkRegion\(((?:\(\d+,\d+,\d+,\d+\))+)\)",
                      self.adb("shell", "dumpsys", "window", "InputMethod"))
        if not m:
            return None
        # the region can hold several rectangles (a toolbar above the keys): the keyboard starts at the highest one
        return min(int(top) for top in re.findall(r"\(\d+,(\d+),\d+,\d+\)", m.group(1)))

    def _elements(self, strategy, selector):
        """[(Node, element id)] for one Appium search, in the order UiAutomator walks the screen; None on a server error
        (nothing matching answers 200 with an empty list, so anything else is a real error — the tree decides)."""
        status, payload = self._session_call("POST", "/elements",
                                             {"strategy": strategy, "selector": selector, "context": ""}, 30)
        if status != 200:
            return None
        return [(node_from_element(v, i), v.get(ELEMENT_KEY)) for i, v in enumerate(payload.get("value") or [])]

    def _appium_matches(self, p, deadline=None):
        """[(node, element id)] from Appium searches (id, text, description; exact then contains), or None when the
        tree resolver must decide (container, contains, index, another package, a server error, past the deadline)."""
        q = str(p.get("query") or p.get("label") or p.get("id") or "")
        target = p.get("target") or self.package
        # an index must number the same list the ambiguity refusal showed, which per-selector results cannot
        if (not q or p.get("container") or p.get("contains") or p.get("index") is not None
                or target != self.package):
            return None
        lit = _ui_literal(q)
        app = f'.packageName("{self.package}")'
        exact = [f'new UiSelector().resourceIdMatches("(?i)(.*:id/)?{lit}"){app}',
                 f'new UiSelector().textMatches("(?is){lit}"){app}',
                 f'new UiSelector().descriptionMatches("(?is){lit}"){app}']
        contains = [f'new UiSelector().resourceIdMatches("(?i).*:id/.*{lit}.*"){app}',
                    f'new UiSelector().textMatches("(?is).*{lit}.*"){app}',
                    f'new UiSelector().descriptionMatches("(?is).*{lit}.*"){app}']
        etype = p.get("type") or "any"
        if re.fullmatch(r"[A-Za-z][A-Za-z0-9_]*", q):
            # a bare resource id: the direct id search is the fastest
            found = self._elements("id", f"{self.package}:id/{q}")
            if found is None:
                return None
            hits = [(n, e) for n, e in found if n.has_type(etype)]
            if hits:
                return hits
        for group in (exact, contains):
            for selector in group:
                # one tree read beats several slow searches on a screen that never goes idle
                if deadline is not None and time.monotonic() >= deadline:
                    return None
                found = self._elements("-android uiautomator", selector)
                if found is None:
                    return None
                hits = [(n, e) for n, e in found if n.has_type(etype)]
                if hits:
                    return hits
        return []

    def _accept_permission_in_front(self):
        """Accept a recognised permission dialog in front; True when a dialog is still in front."""
        if "permissioncontroller" not in self.adb("shell", "dumpsys window | grep -m1 mCurrentFocus"):
            return False
        return self.drain_permissions(self.screen()).permission_dialog() is not None

    def _blocked_by_alert(self):
        """A tap refused because a system dialog the driver could not answer is in front: the click would land on its
        buttons."""
        return {"ok": False, "error": "UNEXPECTED_ALERT",
                "unexpectedAlert": self.unexpected_alert or "a system dialog the driver could not accept"}

    def _for_the_app(self, p):
        return (p.get("target") or self.package) == self.package

    def _bars(self):
        """The covering bars (app.json android.covering_bar_ids), when they are on screen in the lower half."""
        if not COVERING_BAR_IDS:
            return []
        _, h = self.size()
        found = self._elements("-android uiautomator", 'new UiSelector().resourceIdMatches('
                               f'".*:id/({"|".join(COVERING_BAR_IDS)})").packageName("{self.package}")')
        if found is None:
            return None        # a failed lookup is not "no bars on screen": the tree decides
        return [n for n, _ in found if n.displayed and n.bounds[1] > h // 2 and n.bounds[3] > n.bounds[1]]

    def _reachable(self, node, bars):
        """The part of `node` a tap can reach (Screen.visible_part for a node without its tree), "tree" when only the
        tree can tell: it overlaps a bar, and a dialog drawn over the bar is told apart by its window."""
        w, h = self.size()
        x1, y1, x2, y2 = node.bounds
        vx1, vy1, vx2, vy2 = max(x1, 0), max(y1, 0), min(x2, w), min(y2, h)
        for bar in bars:
            _, by1, _, by2 = bar.bounds
            if by1 < vy2 and by2 > vy1 and not node.id.startswith(BAR_PART_PREFIXES):
                # only the tree knows whether it lies under the bar or in a dialog drawn over it
                return "tree"
        if vx2 - vx1 < 8 or vy2 - vy1 < 8 or not node.displayed:
            return None
        return vx1, vy1, vx2, vy2

    def _appium_pick(self, p, deadline=None):
        """(node, element id, reachable box) for the query — the same pick as `resolve`: the first visible match, else
        the first match — None when nothing matches, "tree" when the tree resolver must decide."""
        matches = self._appium_matches(p, deadline)
        if matches is None:
            return "tree"
        if not matches:
            return None
        # the bars only cover the lower half: no lookup for them when every match is above it
        half = self.size()[1] // 2
        bars = []
        if any(n.bounds[3] > half for n, _ in matches):
            if deadline is not None and time.monotonic() >= deadline:
                return "tree"      # the bars are one more search, seconds long on a screen that never goes idle
            bars = self._bars()
        if bars is None:
            return "tree"
        rows = []
        for node, element in matches:
            box = self._reachable(node, bars)
            if box == "tree":
                return "tree"
            rows.append((node, element, box))
        visible = [r for r in rows if r[2] is not None]
        if not visible:
            return "tree"      # the tree's one exact group (id, text and description together) may hold a visible match
        return visible[0]

    def find(self, p):
        """/find: is the element on screen now? Polls up to `timeout` (default 1 s)."""
        end = time.monotonic() + float(p.get("timeout", 1.0))
        if p.get("field"):
            return self._find_tree(p, end)
        self._accept_permission_in_front()
        while True:
            pick = self._appium_pick(p, end)
            if pick == "tree":
                return self._find_tree(p, end)
            if pick is not None:
                node, _element, box = pick
                return node_payload(node, box)
            if time.monotonic() >= end:
                return {"found": False, "determinate": True}
            self._accept_permission_in_front()     # one that came up during the wait
            time.sleep(0.25)

    def _find_tree(self, p, end):
        """find() through our own /source resolver."""
        while True:
            screen = self.drain_permissions(self.screen())
            node = self.resolve_field(screen, p) if p.get("field") else self.resolve(screen, p)
            if node is None and p.get("field") and time.monotonic() >= end:
                node = self.resolve_field(screen, p, strict=False)
            if node is not None:
                return node_payload(node, screen.visible_part(node))
            if time.monotonic() >= end:
                return {"found": False, "determinate": True}
            time.sleep(0.25)

    def tap(self, p):
        """/tap: by coordinates (`x`/`y`, `ptX`/`ptY` pixels, `nx`/`ny` fractions) or by query (waits up to `timeout`).
        Errors: NO_MATCH, OFF_SCREEN, COVERED, UNEXPECTED_ALERT, CLICK_FAILED (may have landed; never repeated)."""
        if "nx" in p and "ny" in p:
            w, h = self.size()
            return touch_answer(self.tap_point(float(p["nx"]) * w, float(p["ny"]) * h), mode="coord")
        for kx, ky in (("ptX", "ptY"), ("x", "y")):
            if kx in p and ky in p and not p.get("query"):
                return touch_answer(self.tap_point(p[kx], p[ky]), mode="coord", space="points")
        end = time.monotonic() + float(p.get("timeout", 4.0))
        if self._accept_permission_in_front() and self._for_the_app(p):
            return self._blocked_by_alert()
        while True:
            pick = self._appium_pick(p, end)
            if pick == "tree":
                return self._tap_tree(p, end)
            if pick is not None or time.monotonic() >= end:
                break
            if self._accept_permission_in_front() and self._for_the_app(p):     # one that came up during the wait
                return self._blocked_by_alert()
            time.sleep(0.3)
        if pick is None:
            return self._return_key_or_no_match(p)
        node, _, box = pick
        _, y = node.center_of(box)
        if y > self.size()[1] * 0.4:
            pick = self._pick_above_keyboard(p, pick, y)
            if isinstance(pick, dict):
                return pick
        return self._click(p, pick)

    def _click(self, p, pick):
        """tap() for a server pick: its element click, and with `confirm` whether the screen changed."""
        node, element, box = pick
        x, y = node.center_of(box)
        before = self.screen().signature(p.get("target") or self.package) if p.get("confirm") else None
        # a partly covered target never gets here: the tree path taps its reachable part
        status, payload = self._session_call("POST", f"/element/{element}/click", {})   # no answer raises (see _send_gesture)
        if status != 200:
            error = (payload.get("value") or {}).get("error", "") if isinstance(payload.get("value"), dict) else ""
            if error in STALE_ERRORS:
                # stale element: decide again from the current screen, never tap the old point
                return self._tap_tree(p, time.monotonic() + 2.0)
            # any other failure may have clicked already; tapping again could act twice
            return {"ok": False, "error": "CLICK_FAILED", "note": f"HTTP {status} {error}".strip()}
        result = {"ok": True, "x": x, "y": y, "id": node.id, "label": node.label, "value": node.value,
                  "selected": node.state, "elementType": element_type_name(node), "mode": "click"}
        if before is not None:
            result["changed"] = self._changed_since(p, before)
        return result

    def _return_key_or_no_match(self, p):
        """A tap whose query matches nothing: a return-key word while the keyboard is up presses ENTER, anything else
        is NO_MATCH."""
        if str(p.get("query", "")).lower() in RETURN_KEY_WORDS and self.keyboard_shown():
            if not self.press_keycode(KEYCODE_ENTER):
                return {"ok": False, "error": "CLICK_FAILED", "note": "the server refused the ENTER key"}
            return {"ok": True, "returnKey": True, "note": "pressed the keyboard return key (ENTER)"}
        return {"ok": False, "error": "NO_MATCH"}

    def _pick_above_keyboard(self, p, pick, y):
        """The pick again with the keyboard closed when the target lies under it; a dict when the tap cannot go on
        (the target went away, is still covered, or only the tree resolver can decide)."""
        keyboard_top = self.keyboard_top()
        if keyboard_top is None or y < keyboard_top:
            return pick
        if self.keyboard_shown():          # Back only while the keyboard is up, so it never navigates
            self.press_keycode(KEYCODE_BACK)
        time.sleep(0.6)
        pick = self._appium_pick(p, time.monotonic() + 2.0)
        if pick == "tree":
            return self._tap_tree(p, time.monotonic() + 2.0)
        if pick is None:
            return {"ok": False, "error": "NO_MATCH", "note": "gone once the keyboard closed"}
        node, _, box = pick
        keyboard_top = self.keyboard_top()
        if keyboard_top is not None and node.center_of(box)[1] >= keyboard_top:
            return {"ok": False, "error": "COVERED", "note": "under the keyboard"}
        return pick

    def _changed_since(self, p, before):
        """Did the screen change within 2 s of a tap? None when it cannot be read: the tap has happened, so a read
        error must never surface as a failure the caller answers by tapping again."""
        window = time.monotonic() + 2.0
        try:
            while time.monotonic() < window:
                time.sleep(0.15)
                if self.screen().signature(p.get("target") or self.package) != before:
                    return True
        except DEVICE_ERRORS:
            return None
        return False

    def _tap_tree(self, p, end, settles=0):
        """tap() through our own /source resolver and a coordinate tap."""
        while True:
            screen = self.drain_permissions(self.screen())
            if screen.permission_dialog() is not None and self._for_the_app(p):
                return self._blocked_by_alert()
            node = self.resolve(screen, p)
            if node is not None or time.monotonic() >= end:
                break
            time.sleep(0.3)
        if node is None:
            return self._return_key_or_no_match(p)
        # Tap only once the target stops moving: rows of a sheet sliding in already exist while they move.
        settle_end = time.monotonic() + 1.5
        while time.monotonic() < settle_end:
            time.sleep(0.2)
            again = self.drain_permissions(self.screen())
            if again.permission_dialog() is not None and self._for_the_app(p):
                return self._blocked_by_alert()
            moved = self.resolve(again, p)
            if moved is None:
                # it went away while settling: never tap where it was — look again, a bounded number of times
                if settles >= 2:
                    return {"ok": False, "error": "NO_MATCH", "note": "kept disappearing while settling"}
                return self._tap_tree(p, end, settles + 1)
            steady = moved.bounds == node.bounds
            screen, node = again, moved
            if steady:
                break
        return self._tap_settled_node(p, screen, node)

    def _tap_settled_node(self, p, screen, node):
        """_tap_tree() once its target stopped moving: a coordinate tap at the centre of the node's visible part, and
        with `confirm` whether the screen changed."""
        box = screen.visible_part(node)
        if box is None:
            x, y = node.center_of(node.bounds)
            # replay answers COVERED by scrolling the target into view and tapping again
            error = "COVERED" if screen.visible_part(node, behind_bars=True) else "OFF_SCREEN"
            return {"ok": False, "error": error, "x": x, "y": y}
        x, y = node.center_of(box)
        keyboard_top = self.keyboard_top() if any(n.focused and n.is_field for n in screen.nodes) else None
        if keyboard_top is not None and y >= keyboard_top:
            # under the keyboard: close it (Back only while it is up, so it never navigates)
            if self.keyboard_shown():
                self.press_keycode(KEYCODE_BACK)
            time.sleep(0.6)
            screen = self.screen()
            node = self.resolve(screen, p)
            box = screen.visible_part(node) if node is not None else None
            if box is None:
                return {"ok": False, "error": "COVERED", "note": "under the keyboard"}
            x, y = node.center_of(box)
        before = screen.signature(p.get("target") or self.package) if p.get("confirm") else None
        if not self.tap_point(x, y):
            return touch_answer(False)
        result = {"ok": True, "x": x, "y": y, "id": node.id, "label": node.label, "value": node.value,
                  "selected": node.state, "elementType": element_type_name(node), "mode": "tap"}
        if before is not None:
            result["changed"] = self._changed_since(p, before)
        return result

    def type(self, p):
        """/type: replace a field's text, read it back and retry once on a mismatch (passwords: length only)."""
        text = str(p.get("text") or "")
        if p.get("focused"):
            status, _ = self._session_call("POST", "/keys", {"text": text})
            return {"ok": status == 200, "focused": True, "typed": len(text)}
        end = time.monotonic() + float(p.get("timeout", 8.0))
        while True:
            screen = self.drain_permissions(self.screen())
            node = self.resolve_field(screen, p)
            if node is not None or time.monotonic() >= end:
                break
            time.sleep(0.25)
        if node is None:
            node = self.resolve_field(screen, p, strict=False)
        if node is None:
            return {"ok": False, "error": "NO_FIELD"}
        element = self._element_for(screen, node)
        if element is None:
            return {"ok": False, "error": "NO_FIELD", "detail": "field left the screen before it could be typed"}
        got = ""
        for attempt in (1, 2):
            if attempt == 2:
                self._session_call("POST", f"/element/{element}/clear", {})
            self._session_call("POST", f"/element/{element}/value", {"text": text, "replace": True})
            _, payload = self._session_call("GET", f"/element/{element}/text")
            got = str(payload.get("value") or "")
            if (len(got) == len(text)) if node.password else (got == text):
                result = {"ok": True, "attempts": attempt, "elementType": element_type_name(node),
                          "placeholder": node.hint, "id": node.id}
                if node.password:
                    result.update(secure=True, maskLen=len(got))
                else:
                    result["value"] = got
                return result
        if node.password:
            return {"ok": False, "error": "SECURE_LEN_MISMATCH", "maskLen": len(got), "expectedLen": len(text)}
        return {"ok": False, "error": "TYPE_MISMATCH", "value": got, "expected": text}

    def _element_for(self, screen, node):
        """A server element id for a parsed node, for the calls that need one (typing). By resource-id when it
        is unique in the app, else by the node's position among the app's fields in document order."""
        if node.rid and sum(1 for n in screen.in_package(node.package) if n.rid == node.rid) == 1:
            body = {"strategy": "id", "selector": node.rid}
        else:
            fields = [n for n in screen.in_package(node.package) if n.is_field]
            k = fields.index(node) + 1
            body = {"strategy": "xpath",
                    "selector": f"(//*[@package='{node.package}' and (contains(@class,'EditText') or "
                                f"contains(@class,'AutoCompleteTextView'))])[{k}]"}
        status, payload = self._session_call("POST", "/element", body)
        return (payload.get("value") or {}).get(ELEMENT_KEY) if status == 200 else None

    def describe(self, p):
        """/describe: actionable and readable elements on screen, capped per id so repeated rows cannot crowd others out."""
        screen = self.drain_permissions(self.screen())
        cap, max_per_id = int(p.get("max", 40)), int(p.get("maxPerId", 6))
        include_text = bool(p.get("includeText"))
        out, per_id = [], {}
        packages = [p.get("target") or self.package]
        if screen.permission_dialog():
            packages += sorted(pk for pk in screen.packages() if "permissioncontroller" in pk)
        for n in (n for pk in packages for n in screen.in_package(pk)):
            if len(out) >= cap:
                break
            wanted = (n.clickable or n.checkable or n.is_field or (n.id and n.short_class == "ImageView")
                      or (include_text and n.text and n.short_class.endswith("TextView")))
            if not wanted or screen.visible_part(n) is None:
                continue
            if n.id:
                if per_id.get(n.id, 0) >= max_per_id:
                    continue
                per_id[n.id] = per_id.get(n.id, 0) + 1
            payload = node_payload(n, screen.visible_part(n))
            out.append({"type": payload["elementType"], "id": n.id, "label": n.label, "value": n.value,
                        "hint": n.hint, "selected": n.state, "enabled": n.enabled, "clickable": n.clickable,
                        "x": payload["x"], "y": payload["y"], "w": payload["w"], "h": payload["h"]})
        return {"ok": True, "count": len(out), "elements": out}

    def probe(self, p):
        """/probe: which of `queries` are on screen right now — one read answers all of them. scope='system'
        looks outside the app too (a permission dialog, another app's sheet)."""
        queries = [q for q in (p.get("queries") or []) if q]
        screen = self.screen()
        nodes = screen.nodes if p.get("scope") in ("system", "springboard") else screen.in_package(self.package)
        haystack = [w.lower() for n in nodes if screen.visible_part(n) for w in n.words()]
        return {"ok": True, "present": [q for q in queries if any(q.lower() in w for w in haystack)]}

    def swipe(self, direction, percent=0.7):
        """A finger swipe in `direction` (finger-named, as on iOS: 'up' moves you further down the page) over the
        middle band of the screen, clear of the status bar and the navigation bar."""
        w, h = self.size()
        top, bottom = int(h * 0.2), int(h * 0.8)
        cx, span_x, span_y = w // 2, int(w * 0.35 * percent / 0.7), int((bottom - top) * percent / 2)
        cy = (top + bottom) // 2
        points = {"up": (cx, cy + span_y, cx, cy - span_y), "down": (cx, cy - span_y, cx, cy + span_y),
                  "left": (cx + span_x, cy, cx - span_x, cy), "right": (cx - span_x, cy, cx + span_x, cy)}
        x1, y1, x2, y2 = points.get(direction, points["up"])
        return self.drag_points(x1, y1, x2, y2, duration=0.35)

    def scroll(self, p):
        self.drain_permissions(self.screen())
        return touch_answer(self.swipe(p.get("direction", "up")))

    def scroll_to(self, p):
        """/scrollTo: small swipes until `query` is genuinely on screen; reverses once at the end of the list
        (an unchanged screen after a swipe), then gives up — the iOS handleScrollTo contract."""
        query = str(p.get("query") or "")
        if not query:
            return {"ok": False, "error": "NO_QUERY"}
        max_steps = int(p.get("maxSteps", 12))

        def on_screen(screen):
            node = self.resolve(screen, {"query": query})
            return node is not None and screen.visible_part(node) is not None

        screen = self.drain_permissions(self.screen())
        if on_screen(screen):
            return {"ok": True, "steps": 0, "note": "already on screen"}
        direction, reversed_once = "up", False
        for step in range(1, max_steps + 1):
            before = screen.signature(self.package) + str([n.bounds for n in screen.in_package(self.package)][:40])
            self.swipe(direction, percent=0.3)
            time.sleep(0.4)
            screen = self.screen()
            if on_screen(screen):
                return {"ok": True, "steps": step}
            after = screen.signature(self.package) + str([n.bounds for n in screen.in_package(self.package)][:40])
            if after == before:
                if reversed_once:
                    return {"ok": False, "error": "END_OF_LIST", "steps": step}
                direction, reversed_once = "down", True
        return {"ok": False, "error": "NOT_REACHED", "steps": max_steps}

    def drag(self, p):
        w, h = self.size()
        return touch_answer(self.drag_points(float(p["nx1"]) * w, float(p["ny1"]) * h, float(p["nx2"]) * w,
                                             float(p["ny2"]) * h, float(p.get("duration", 0.6))))

    def back(self):
        status, _ = self._session_call("POST", "/back", {})
        return touch_answer(status == 200)

    def tap_anchored(self, p):
        """/tapAnchored: tap the control of `targetType` that shares a row with the visible anchor text."""
        anchor = str(p.get("anchor") or "").lower()
        if not anchor:
            return {"ok": False, "error": "NO_ANCHOR"}
        screen = self.drain_permissions(self.screen())
        target_type = p.get("targetType") or "button"
        texts = [n for n in screen.in_package(self.package)
                 if anchor in (n.text + " " + n.desc).lower() and screen.visible_part(n)]
        if not texts:
            return {"ok": False, "error": "ANCHOR_NOT_VISIBLE"}
        text = texts[0]
        ancestor = text.parent
        while ancestor is not None:
            candidates = [n for n in ancestor.subtree() if n is not text and n.has_type(target_type)
                          and (n.clickable or target_type != "button") and screen.visible_part(n)]
            if candidates:
                y = text.center_of(text.bounds)[1]
                best = min(candidates, key=lambda n: abs(n.center_of(n.bounds)[1] - y))
                x, cy = best.center_of(screen.visible_part(best))
                return touch_answer(self.tap_point(x, cy), x=x, y=cy, id=best.id)
            ancestor = ancestor.parent
        return {"ok": False, "error": "ANCHOR_OR_TARGET_NOT_FOUND"}

    def reveal_and_tap(self, p):
        """/revealAndTap: tap the reveal point, then the target on the auto-hiding overlay, in one call."""
        w, h = self.size()
        rx, ry = float(p.get("revealNx", 0.25)) * w, float(p.get("revealNy", 0.28)) * h
        if "targetX" in p and "targetY" in p:
            if self.resolve(self.screen(), p) is None:
                self.tap_point(rx, ry)
                time.sleep(0.6)
            return touch_answer(self.tap_point(p["targetX"], p["targetY"]), mode="coord", x=p["targetX"], y=p["targetY"])
        self.tap_point(rx, ry)
        for _ in range(10):
            screen = self.screen()
            node = self.resolve(screen, p)
            box = screen.visible_part(node) if node else None
            if box:
                x, y = node.center_of(box)
                return touch_answer(self.tap_point(x, y), x=x, y=y, id=node.id)
            time.sleep(0.12)
        return {"ok": False, "error": "TARGET_NOT_ON_HUD"}

    def set_picker(self, p):
        """NumberPicker wheels, left to right: swipe each wheel until its shown value matches."""
        values = [str(v) for v in (p.get("values") or [])]
        screen = self.screen()
        wheels = [n for n in screen.in_package(self.package) if n.short_class == "NumberPicker"]
        if not wheels:
            return {"ok": False, "error": "NO_PICKER"}
        for wheel, want in zip(wheels, values):
            for _ in range(40):
                if self._picker_value(wheel) == want:
                    break
                x1, y1, x2, y2 = wheel.bounds
                cx = (x1 + x2) // 2
                self.drag_points(cx, (y1 + y2) // 2 + (y2 - y1) // 6, cx, (y1 + y2) // 2 - (y2 - y1) // 6, 0.2)
                time.sleep(0.25)
                screen = self.screen()
                wheel = next((n for n in screen.in_package(self.package) if n.short_class == "NumberPicker"
                              and n.bounds == wheel.bounds), wheel)
            else:
                return {"ok": False, "error": f"VALUE_NOT_REACHED: {want}"}
        return {"ok": True, "wheels": len(wheels)}

    @staticmethod
    def _picker_value(wheel):
        """The value a NumberPicker shows in its centre slot (its EditText child)."""
        field = next((c for c in wheel.subtree() if c.is_field), None)
        return field.text if field else ""

    def launch(self, p):
        """Start `bundleId` (default the app under test) and point every later query at it. The app under test
        first gets the UI language in p["locale"] (en_US when absent), set per app, not per phone."""
        bundle = p.get("bundleId") or APP_PACKAGE
        self.package = bundle
        if bundle == APP_PACKAGE:
            locale = str(p.get("locale") or "en_US").replace("_", "-")
            self.adb("shell", "cmd", "locale", "set-app-locales", bundle, "--locales", locale)
            out = self.adb("shell", "am", "start", "-n", f"{bundle}/{APP_ACTIVITY}")
        else:
            out = self.adb("shell", "monkey", "-p", bundle, "-c", "android.intent.category.LAUNCHER", "1")
        ok = "Error" not in out and "No activities found" not in out
        return {"ok": ok, **({} if ok else {"error": out[-200:]})}

    def terminate(self, package=None):
        """Force-stop, then check with pidof that the process is really gone."""
        package = package or APP_PACKAGE
        for _ in range(3):
            self.adb("shell", "am", "force-stop", package)
            if not self.adb("shell", "pidof", package):
                return {"ok": True}
            time.sleep(0.5)
        return {"ok": False, "error": "still running after 3 force-stops"}

    def reset_app(self):
        """The per-test reset: force-stop, then `pm clear` (logs out and revokes runtime permissions)."""
        stopped = self.terminate()
        out = self.adb("shell", "pm", "clear", APP_PACKAGE)
        if "Success" not in out:
            return {"ok": False, "error": f"pm clear: {out[-200:]}", **stopped}
        return {"ok": stopped.get("ok") is True, "cleared": True}


def _only_serial():
    """The phone to drive when none is named: the alphabetically-first online one (same rule as iOS)."""
    try:
        out = subprocess.run(["adb", "devices"], capture_output=True, text=True, timeout=15).stdout
    except (OSError, subprocess.SubprocessError):
        return ""
    serials = sorted(line.split()[0] for line in out.splitlines()[1:] if line.endswith("\tdevice"))
    return serials[0] if serials else ""


if __name__ == "__main__":
    device = AndroidDevice()
    if sys.argv[1:] == ["session"]:
        print(device.new_session())
    elif sys.argv[1:] == ["smoke"]:
        packages = device.screen().packages()
        print(json.dumps({"ok": True, "packages": sorted(packages)}))
    else:
        sys.exit(__doc__)
