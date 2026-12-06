"""Loopback-only MCP Streamable HTTP broker for a Blendy Blender session.

This module intentionally uses only the Python standard library. Blender RPC
operations are executed by the Blender main-thread bridge, never in HTTP threads.
"""
from __future__ import annotations

import json
import secrets
import socket
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer


TOOLS = [
    {"name":"scene_summary","description":"Read the active scene name, frame, render engine, and object counts.","inputSchema":{"type":"object","properties":{}} ,"permission":"scene_read","write":False},
    {"name":"list_objects","description":"List objects in the active scene with type and transforms.","inputSchema":{"type":"object","properties":{}} ,"permission":"scene_read","write":False},
    {"name":"get_object","description":"Read one object by exact name.","inputSchema":{"type":"object","required":["name"],"properties":{"name":{"type":"string"}}},"permission":"scene_read","write":False},
    {"name":"list_materials","description":"List materials currently available in the Blender file.","inputSchema":{"type":"object","properties":{}} ,"permission":"scene_read","write":False},
    {"name":"create_primitive","description":"Create a mesh primitive. This modifies the open Blender scene and requires user approval.","inputSchema":{"type":"object","required":["primitive"],"properties":{"primitive":{"type":"string","enum":["CUBE","UV_SPHERE","CYLINDER","CONE","TORUS","PLANE"]},"name":{"type":"string"},"location":{"type":"array","items":{"type":"number"},"minItems":3,"maxItems":3}}},"permission":"object_write","write":True},
    {"name":"set_transform","description":"Set location, rotation (degrees), or scale for a named object. Requires user approval.","inputSchema":{"type":"object","required":["name"],"properties":{"name":{"type":"string"},"location":{"type":"array","items":{"type":"number"},"minItems":3,"maxItems":3},"rotation_degrees":{"type":"array","items":{"type":"number"},"minItems":3,"maxItems":3},"scale":{"type":"array","items":{"type":"number"},"minItems":3,"maxItems":3}}},"permission":"object_write","write":True},
    {"name":"create_material","description":"Create and assign a simple Principled BSDF material with an RGBA base color. Requires user approval.","inputSchema":{"type":"object","required":["object_name","color"],"properties":{"object_name":{"type":"string"},"name":{"type":"string"},"color":{"type":"array","items":{"type":"number","minimum":0,"maximum":1},"minItems":4,"maxItems":4}}},"permission":"material_write","write":True},
    {"name":"create_light","description":"Create a point, area, sun, or spot light with explicit energy and color. Requires user approval.","inputSchema":{"type":"object","properties":{"name":{"type":"string"},"type":{"type":"string","enum":["POINT","AREA","SUN","SPOT"]},"location":{"type":"array","items":{"type":"number"},"minItems":3,"maxItems":3},"energy":{"type":"number","minimum":0,"maximum":100000},"color":{"type":"array","items":{"type":"number","minimum":0,"maximum":1},"minItems":3,"maxItems":3}}},"permission":"lighting_write","write":True},
    {"name":"create_camera","description":"Create a camera at an explicit location and rotation in degrees. Requires user approval.","inputSchema":{"type":"object","properties":{"name":{"type":"string"},"location":{"type":"array","items":{"type":"number"},"minItems":3,"maxItems":3},"rotation_degrees":{"type":"array","items":{"type":"number"},"minItems":3,"maxItems":3},"lens":{"type":"number","minimum":1,"maximum":500}}},"permission":"camera_write","write":True},
    {"name":"keyframe_transform","description":"Insert location, rotation, and scale keyframes for a named object at a frame. Requires user approval.","inputSchema":{"type":"object","required":["name","frame"],"properties":{"name":{"type":"string"},"frame":{"type":"integer","minimum":0,"maximum":1000000}}},"permission":"animation_write","write":True},
]


class BlendyMCPServer:
    def __init__(self, rpc_port: int, rpc_token: str, permissions, approve_callback=None):
        self.rpc_port = int(rpc_port)
        self.rpc_token = rpc_token
        self.permissions = permissions
        self.protocol_versions = {"2025-03-26", "2024-11-05"}
        self.approve_callback = approve_callback or (lambda tool, args: False)
        self.token = secrets.token_urlsafe(32)
        self.server = None
        self.thread = None
        self.endpoint = ""

    @property
    def running(self):
        return self.server is not None

    def start(self):
        manager = self

        class Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"
            def log_message(self, *_):
                return
            def _headers(self, code, content_type="application/json"):
                self.send_response(code)
                self.send_header("Content-Type", content_type)
                self.send_header("Cache-Control", "no-store")
                self.send_header("Access-Control-Allow-Origin", "null")
                self.send_header("Access-Control-Allow-Headers", "Authorization, Content-Type, Mcp-Session-Id, Mcp-Protocol-Version")
                self.send_header("Access-Control-Allow-Methods", "POST, OPTIONS")
                self.send_header("Content-Length", "0")
                self.end_headers()
            def do_OPTIONS(self):
                self._headers(204)
            def do_GET(self):
                self._headers(405)
            def do_POST(self):
                if self.path != "/mcp":
                    self._headers(404); return
                if self.client_address[0] not in ("127.0.0.1", "::1"):
                    self._headers(403); return
                origin=self.headers.get("Origin")
                if origin and origin not in ("http://127.0.0.1", "http://localhost", "http://[::1]"):
                    self._headers(403); return
                if not secrets.compare_digest(self.headers.get("Authorization", ""), "Bearer " + manager.token):
                    self._headers(401); return
                try:
                    accepted=self.headers.get("Accept", "")
                    if "application/json" not in accepted or "text/event-stream" not in accepted:
                        raise ValueError("MCP clients must accept application/json and text/event-stream")
                    size = int(self.headers.get("Content-Length", "0"))
                    if size <= 0 or size > 1_000_000: raise ValueError("Invalid request size")
                    request = json.loads(self.rfile.read(size))
                    if not self._has_initialize(request) and self.headers.get("Mcp-Protocol-Version") not in manager.protocol_versions:
                        self._headers(400); return
                    response = manager.dispatch(request)
                    if response is None:
                        self._headers(202); return
                    body = json.dumps(response).encode("utf-8")
                    self.send_response(200)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Cache-Control", "no-store")
                    if isinstance(request,dict) and request.get("method")=="initialize":
                        self.send_header("Mcp-Protocol-Version", response.get("result",{}).get("protocolVersion", "2024-11-05"))
                    self.send_header("Content-Length", str(len(body)))
                    self.end_headers(); self.wfile.write(body)
                except Exception as exc:
                    body=json.dumps({"jsonrpc":"2.0","id":None,"error":{"code":-32600,"message":str(exc)}}).encode()
                    self.send_response(400); self.send_header("Content-Type","application/json"); self.send_header("Content-Length",str(len(body))); self.end_headers(); self.wfile.write(body)

            @staticmethod
            def _has_initialize(request):
                if isinstance(request,dict):return request.get("method")=="initialize"
                return isinstance(request,list) and any(isinstance(item,dict) and item.get("method")=="initialize" for item in request)

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.server.daemon_threads = True
        self.endpoint = f"http://127.0.0.1:{self.server.server_address[1]}/mcp"
        self.thread = threading.Thread(target=self.server.serve_forever, name="BlendyMCP", daemon=True)
        self.thread.start()
        return self.endpoint

    def stop(self):
        server, self.server = self.server, None
        if server:
            server.shutdown(); server.server_close()
        self.endpoint = ""

    def is_connected(self):
        try:
            with socket.create_connection(("127.0.0.1",self.rpc_port),timeout=0.2) as sock:
                sock.sendall(json.dumps({"token":self.rpc_token,"tool":"session_status","arguments":{}}).encode()+b"\n")
                sock.settimeout(0.4); data=sock.recv(4096)
                return bool(json.loads(data.split(b"\n",1)[0]).get("ok"))
        except (OSError,ValueError,json.JSONDecodeError):
            return False

    def dispatch(self, request):
        if isinstance(request, list):
            replies=[]
            for item in request:
                reply=self._rpc(item)
                if reply is not None:replies.append(reply)
            return replies
        return self._rpc(request)

    def _rpc(self, request):
        if not isinstance(request, dict) or request.get("jsonrpc") != "2.0":
            return {"jsonrpc":"2.0","id":None,"error":{"code":-32600,"message":"Invalid JSON-RPC request"}}
        method, rid, params = request.get("method"), request.get("id"), request.get("params") or {}
        if method == "notifications/initialized": return None
        if method == "initialize":
            requested=params.get("protocolVersion")
            version=requested if requested in self.protocol_versions else "2024-11-05"
            return {"jsonrpc":"2.0","id":rid,"result":{"protocolVersion":version,"capabilities":{"tools":{"listChanged":False}} ,"serverInfo":{"name":"Blendy Blender Tools","version":"1.0.0"}}}
        if method == "ping": return {"jsonrpc":"2.0","id":rid,"result":{}}
        if method == "tools/list":
            allowed=[t for t in TOOLS if bool(self.permissions.get(t["permission"],t["permission"]=="scene_read"))]
            return {"jsonrpc":"2.0","id":rid,"result":{"tools":[{k:v for k,v in tool.items() if k not in ("permission","write")} for tool in allowed]}}
        if method == "tools/call":
            call=params or {}; name=call.get("name"); args=call.get("arguments") or {}
            tool=next((t for t in TOOLS if t["name"]==name),None)
            if not tool:return {"jsonrpc":"2.0","id":rid,"error":{"code":-32602,"message":"Unknown Blendy tool"}}
            if not self.permissions.get(tool["permission"],tool["permission"]=="scene_read"):
                return {"jsonrpc":"2.0","id":rid,"result":{"content":[{"type":"text","text":"Permission disabled in Blendy settings."}],"isError":True}}
            if tool["write"] and not self.approve_callback(name,args):
                return {"jsonrpc":"2.0","id":rid,"result":{"content":[{"type":"text","text":"The user denied this Blender edit."}],"isError":True}}
            try:
                result=self._blender_rpc(name,args)
                content={"content":[{"type":"text","text":json.dumps(result,ensure_ascii=False)}]}
                return {"jsonrpc":"2.0","id":rid,"result":content}
            except Exception as exc:
                return {"jsonrpc":"2.0","id":rid,"result":{"content":[{"type":"text","text":str(exc)}],"isError":True}}
        return {"jsonrpc":"2.0","id":rid,"error":{"code":-32601,"message":"Method not found"}}

    def _blender_rpc(self, name, arguments):
        payload=json.dumps({"token":self.rpc_token,"tool":name,"arguments":arguments}).encode("utf-8")
        with socket.create_connection(("127.0.0.1",self.rpc_port),timeout=20) as sock:
            sock.sendall(payload+b"\n")
            chunks=[]
            while True:
                chunk=sock.recv(65536)
                if not chunk:break
                chunks.append(chunk)
                if b"\n" in chunk:break
        if not chunks:raise RuntimeError("Blender session is not connected")
        response=json.loads(b"".join(chunks).split(b"\n",1)[0])
        if not response.get("ok"):raise RuntimeError(response.get("error","Blender tool failed"))
        return response.get("result",{})
