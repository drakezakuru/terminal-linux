"""Local stdio MCP transport for one named guest desktop. No lifecycle tools."""

import base64
import json

from . import __version__
from .common import TerminalLinuxError

PROTOCOLS = ("2025-11-25", "2025-06-18", "2025-03-26", "2024-11-05")
MAX_LINE = 128 * 1024
PREFIX = "terminal_linux_"


def integer(description, low=0, high=4095):
    return {"type": "integer", "description": description, "minimum": low, "maximum": high}


def string(description, limit, **extras):
    return {"type": "string", "description": description, "minLength": 1, "maxLength": limit, **extras}


def tool(name, description, fields=None, required=(), *, readonly=False):
    return {
        "name": PREFIX + name, "description": description,
        "inputSchema": {"type": "object", "properties": fields or {}, "required": list(required),
                        "additionalProperties": False},
        "annotations": {"readOnlyHint": readonly, "destructiveHint": not readonly,
                        "idempotentHint": readonly, "openWorldHint": not readonly},
    }


X = integer("Horizontal guest pixel from the latest screenshot, starting at zero.")
Y = integer("Vertical guest pixel from the latest screenshot, starting at zero.")
TOOLS = {info["name"]: info for info in (
    tool("status", "Check whether the named Debian desktop is ready and whether its network is enabled.", readonly=True),
    tool("screenshot", "See the current guest desktop as PNG with its pixel dimensions. Does not see the host screen.", readonly=True),
    tool("observe", "See the guest desktop as PNG with active-window metadata, or ask for a tight crop. "
         "For input, add the JSON image.x and image.y to PNG pixel coordinates. Focus is sampled, not guaranteed.",
         {"view": string("Desktop (default) or the visible part of the active window. "
                         "If a crop is unavailable, returns the desktop and a fallback reason.",
                         7, enum=["desktop", "window"])}, readonly=True),
    tool("click", "Click inside the guest desktop at a point in its latest screenshot.",
         {"x": X, "y": Y, "button": string("Mouse button (default left).", 6, enum=["left", "middle", "right"]),
          "count": integer("Click count (default one).", 1, 3)}, ("x", "y")),
    tool("drag", "Drag with the left button from (x1,y1) to (x2,y2) in guest pixels.",
         {"x1": X, "y1": Y, "x2": X, "y2": Y}, ("x1", "y1", "x2", "y2")),
    tool("scroll", "Scroll in the guest at a screenshot point; positive is down, negative is up.",
         {"x": X, "y": Y, "steps": integer("Nonzero signed scroll steps.", -20, 20)}, ("x", "y", "steps")),
    tool("key", "Send one key or chord to the guest, such as Enter, Escape, Ctrl+a or Ctrl+Shift+Tab.",
         {"chord": string("Named key or modifier chord.", 64)}, ("chord",)),
    tool("type", "Paste Unicode into the focused guest application using only the guest clipboard (up to 16 KiB UTF-8).",
         {"text": string("Text to paste; NUL characters are not allowed.", 16384),
          "paste": string("standard sends Ctrl+V; terminal sends Ctrl+Shift+V.", 8, enum=["standard", "terminal"])}, ("text",)),
)}


def text_result(text, *, error=False):
    return {"content": [{"type": "text", "text": text}], "isError": error}


def image_result(text, frame):
    result = text_result(text)
    result["content"].append({"type": "image", "data": base64.b64encode(frame.png()).decode("ascii"),
                              "mimeType": "image/png"})
    return result


def call(vm, desktop, name, arguments):
    schema = TOOLS[name]["inputSchema"]
    fields = schema["properties"]
    if (not isinstance(arguments, dict) or arguments.keys() - fields.keys()
            or any(field not in arguments for field in schema["required"])):
        return text_result("Unexpected or missing arguments. Check the tool's input schema.", error=True)
    for key, value in arguments.items():
        rules = fields[key]
        if rules["type"] == "integer":
            valid = type(value) is int and rules["minimum"] <= value <= rules["maximum"]
        else:
            valid = (isinstance(value, str) and rules["minLength"] <= len(value) <= rules["maxLength"]
                     and ("enum" not in rules or value in rules["enum"]))
        if not valid:
            return text_result(f"Invalid argument: {key}.", error=True)
    action = name[len(PREFIX):]
    try:
        if action == "status":
            return text_result(json.dumps(vm.status(), ensure_ascii=False))
        if action == "screenshot":
            frame = desktop.screenshot()
            return image_result(f"Guest screenshot: {frame.width}×{frame.height} pixels; coordinates start at (0,0).", frame)
        if action == "observe":
            frame, metadata = desktop.observe(**arguments)
            return image_result(json.dumps(metadata), frame)
        operation = {"click": desktop.click, "drag": desktop.drag, "scroll": desktop.scroll,
                     "key": desktop.key, "type": desktop.type_text}[action]
        operation(**arguments)
        return text_result("Input sent to the guest. Take a new screenshot to verify the result.")
    except (TerminalLinuxError, OSError) as exc:
        return text_result(str(exc), error=True)


def failure(request_id, code, message):
    return {"jsonrpc": "2.0", "id": request_id, "error": {"code": code, "message": message}}


def success(request_id, result):
    return {"jsonrpc": "2.0", "id": request_id, "result": result}


class Server:
    def __init__(self, vm, desktop):
        self.vm, self.desktop = vm, desktop
        self.version = None

    def handle(self, request):
        if (not isinstance(request, dict) or request.get("jsonrpc") != "2.0"
                or not isinstance(request.get("method"), str)):
            return failure(None, -32600, "Invalid Request")
        if "id" not in request:
            return None  # Notifications, including notifications/initialized, never get a response.
        request_id = request["id"]
        if type(request_id) not in (int, str):
            return failure(None, -32600, "Invalid Request ID")
        method = request["method"]
        params = request.get("params", {})
        if not isinstance(params, dict):
            return failure(request_id, -32602, "Expected an object for params")
        if method == "ping":
            return success(request_id, {})
        if method == "initialize":
            version = params.get("protocolVersion")
            if self.version is not None or not isinstance(version, str):
                return failure(request_id, -32602, "Expected one initialize request with a protocolVersion")
            self.version = version if version in PROTOCOLS else PROTOCOLS[0]
            return success(request_id, {"protocolVersion": self.version, "capabilities": {"tools": {}},
                                        "serverInfo": {"name": "terminal_linux_mcp", "version": __version__},
                                        "instructions": "Control only this guest. Observe with a screenshot, act, then verify with a fresh screenshot."})
        if self.version is None:
            return failure(request_id, -32002, "Initialize the MCP connection first")
        if method == "tools/list":
            return success(request_id, {"tools": list(TOOLS.values())})
        if method == "tools/call":
            name = params.get("name")
            if not isinstance(name, str) or name not in TOOLS:
                return failure(request_id, -32602, "Unknown tool")
            return success(request_id, call(self.vm, self.desktop, name, params.get("arguments", {})))
        return failure(request_id, -32601, "Method not found")

    def serve(self, reader, writer):
        while line := reader.readline(MAX_LINE + 1):
            too_large = len(line) > MAX_LINE
            if too_large:
                response = failure(None, -32700, "Message exceeds the stdio size limit")
            else:
                try:
                    request = json.loads(line.decode("utf-8"))
                except (ValueError, RecursionError):
                    response = failure(None, -32700, "Parse error")
                else:
                    response = self.handle(request)
            if response is not None:
                writer.write(json.dumps(response, separators=(",", ":")).encode("utf-8") + b"\n")
                writer.flush()
            if too_large:
                return
