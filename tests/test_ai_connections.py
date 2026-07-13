"""Managed AI connection, transport, secret, and safety regression."""
from __future__ import annotations
import http.client, json, shutil, sys, tempfile, threading, uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

ROOT=Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path: sys.path.insert(0,str(ROOT))
from TRPG_System.app.ai_connections import ConnectionCatalog,MemorySecretStore,WindowsCredentialStore,PRESETS,validate_url
from TRPG_System.api.server import make_server

SECRET="connection-secret-never-persist"
def check(value,message):
    if not value: raise AssertionError(message)

class Handler(BaseHTTPRequestHandler):
    calls=[]
    def do_POST(self):
        body=json.loads(self.rfile.read(int(self.headers.get("Content-Length","0"))).decode()); self.calls.append((self.path,dict(self.headers),body))
        if self.path.endswith("/responses"): result={"output_text":"ok responses"}
        elif self.path.endswith("/v1/messages"): result={"content":[{"type":"text","text":"ok anthropic"}]}
        elif self.path.endswith("/v1beta/interactions"): result={"output_text":"ok gemini"}
        elif self.path.endswith("/api/chat"): result={"message":{"content":"ok ollama"}}
        elif self.path.endswith("/custom"): result={"result":{"text":"ok custom"}}
        else: result={"choices":[{"message":{"content":"ok chat"}}]}
        raw=json.dumps(result).encode(); self.send_response(200); self.send_header("Content-Length",str(len(raw))); self.end_headers(); self.wfile.write(raw)
    def log_message(self,*args): return

def main():
    check(len(PRESETS)==10,"preset pack incomplete")
    check(PRESETS["custom"]["transport"]=="openai_chat_completions","custom relay default is not OpenAI Chat")
    for unsafe in ("file:///tmp/key","http://10.0.0.2/v1","https://user:pass@example.com/v1"):
        try: validate_url(unsafe); raise AssertionError("unsafe URL accepted: "+unsafe)
        except ValueError: pass
    server=ThreadingHTTPServer(("127.0.0.1",0),Handler); thread=threading.Thread(target=server.serve_forever,daemon=True); thread.start(); base=f"http://127.0.0.1:{server.server_address[1]}"
    with tempfile.TemporaryDirectory(prefix="trpg_connections_") as name:
        root=Path(name)/"TRPG_System"; shutil.copytree(ROOT/"TRPG_System",root,ignore=shutil.ignore_patterns("__pycache__","*.pyc","backups")); (root/"ai"/"connections.json").write_text('{"schema_version":"test","connections":[]}',encoding="utf-8"); secrets=MemorySecretStore(); catalog=ConnectionCatalog(root,secrets)
        transports=[("openai_responses","/v1"),("openai_chat_completions","/v1"),("anthropic_messages",""),("gemini_interactions",""),("ollama_chat",""),("custom_json","/custom")]
        ids=[]
        for transport,suffix in transports:
            payload={"name":transport,"preset_id":"custom","transport":transport,"base_url":base+suffix,"model":"test-model","api_key":SECRET}
            if transport=="custom_json": payload.update({"request_template":{"model":"{{model}}","text":"{{prompt}}"},"headers_template":{"X-Key":"{{api_key}}"},"response_path":"result.text"})
            item=catalog.create(payload); ids.append(item["connection_id"]); result=catalog.provider(item["connection_id"]).generate({"test":transport})
            check(not result.dry_run and result.content.startswith("ok"),transport+" failed")
        disk=(root/"ai"/"connections.json").read_text(encoding="utf-8")
        check(SECRET not in disk and '"api_key":' not in disk,"secret persisted")
        check(SECRET not in json.dumps(catalog.list()),"secret exposed")
        catalog.update(ids[0],{"name":"updated","model":"new-model"}); check(catalog.get(ids[0])["name"]=="updated","update failed")
        blank=catalog.create({"name":"blank custom","preset_id":"custom","transport":"custom_json","base_url":base+"/custom","model":"test","api_key":SECRET})
        blank_result=catalog.provider(blank["connection_id"]).generate({"test":"blank"})
        check(blank_result.metadata.get("error_code")=="invalid_provider_response","blank custom template error is unclear")
        missing_item=catalog.create({"name":"missing","preset_id":"openai","model":"test","api_key":SECRET})
        secrets.delete(missing_item["connection_id"]); reconciled=catalog.reconcile_missing_credentials()
        missing_public=next(item for item in catalog.list() if item["connection_id"]==missing_item["connection_id"])
        check(any(item["connection_id"]==missing_item["connection_id"] and item["changed"] for item in reconciled) and
              missing_public["credential_status"]=="missing" and missing_public["suspended"] and not missing_public["configured"],
              "missing credential metadata was not failed closed")
        catalog.delete(ids[-1],[]); check(secrets.get(ids[-1])=="","secret delete failed")
        managed=make_server(root,"127.0.0.1",0)
        managed_thread=threading.Thread(target=managed.serve_forever,daemon=True);managed_thread.start();port=managed.server_address[1]
        auth_raw=json.dumps({"username":"connection_admin","display_name":"Connection Admin","password":"SafePass_123"}).encode();auth_headers={"Content-Type":"application/json","Origin":f"http://127.0.0.1:{port}"}
        conn=http.client.HTTPConnection("127.0.0.1",port);conn.request("POST","/api/auth/register",auth_raw,auth_headers);auth_response=conn.getresponse();auth_cookie=auth_response.getheader("Set-Cookie").split(";",1)[0];auth_data=json.loads(auth_response.read());conn.close();check(auth_response.status==201,"auth registration failed")
        identity_raw=json.dumps({"role":"dm"}).encode();identity_headers={**auth_headers,"Cookie":auth_cookie,"X-CSRF-Token":auth_data["csrf_token"]}
        conn=http.client.HTTPConnection("127.0.0.1",port);conn.request("POST","/api/lobby/identity",identity_raw,identity_headers);identity_response=conn.getresponse();identity_data=json.loads(identity_response.read());conn.close();check(identity_response.status==200,"DM identity creation failed")
        active_raw=json.dumps({"identity_id":identity_data["identity"]["identity_id"]}).encode()
        conn=http.client.HTTPConnection("127.0.0.1",port);conn.request("POST","/api/auth/active-identity",active_raw,identity_headers);active_response=conn.getresponse();active_response.read();conn.close();check(active_response.status==200,"DM identity activation failed")
        admin_payload={"name":"API managed","preset_id":"openai","model":"test","base_url":"https://api.openai.com/v1","api_key":SECRET}
        raw=json.dumps(admin_payload).encode();headers={"Content-Type":"application/json","Origin":f"http://127.0.0.1:{port}"}
        conn=http.client.HTTPConnection("127.0.0.1",port);conn.request("POST","/api/ai/connections",raw,headers);denied=conn.getresponse();denied.read();conn.close();check(denied.status in {401,403},"unauthorized connection write accepted")
        headers["Cookie"]=auth_cookie;headers["X-CSRF-Token"]=auth_data["csrf_token"];conn=http.client.HTTPConnection("127.0.0.1",port);conn.request("POST","/api/ai/connections",raw,headers);created_response=conn.getresponse();created=json.loads(created_response.read());conn.close();check(created_response.status==200,"authorized private connection write denied")
        check(SECRET not in json.dumps(created) and created_response.getheader("Cache-Control")=="no-store","secret create response was cacheable or leaked")
        conn=http.client.HTTPConnection("127.0.0.1",port);conn.request("GET","/api/ai/connections",headers={"Cookie":auth_cookie});listed=conn.getresponse();listed_body=listed.read().decode();conn.close();check(listed.status==200 and listed.getheader("Cache-Control")=="no-store" and SECRET not in listed_body and "Authorization" not in listed_body,"secret GET response leaked or was cacheable")
        cid=created["connection"]["connection_id"];conn=http.client.HTTPConnection("127.0.0.1",port);conn.request("DELETE",f"/api/ai/connections/{cid}",headers=headers);deleted=conn.getresponse();deleted.read();conn.close();check(deleted.status==200,"authorized connection delete denied")
        managed.shutdown();managed.server_close();managed_thread.join(timeout=5)
    credential=WindowsCredentialStore(); credential_id="test_"+uuid.uuid4().hex
    try:
        credential.set(credential_id,SECRET); check(credential.get(credential_id)==SECRET,"Credential Manager roundtrip failed")
    finally: credential.delete(credential_id)
    server.shutdown();server.server_close();thread.join(timeout=5)
    paths=[x[0] for x in Handler.calls]
    check(any(x.endswith("/responses") for x in paths) and any(x.endswith("/v1/messages") for x in paths) and any(x.endswith("/v1beta/interactions") for x in paths),"native endpoints missing")
    print("PASS: managed AI connections, transports, secrets, and URL safety completed")
if __name__=="__main__":main()
