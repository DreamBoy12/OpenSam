"""Real FastAPI/router/store boundary, synthetic images, no cloud or platform."""
import importlib.util
import io
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import Mock
if importlib.util.find_spec("PIL") is None:
    raise unittest.SkipTest("Optional Pillow dependency required")
from PIL import Image
from fastapi.testclient import TestClient
from im_bridge.agent_base import AgentResult
from im_bridge.config_loader import Config, SessionConfig
from im_bridge.desktop_server import create_app
from im_bridge.desktop_store import DesktopStore
from im_bridge.message_router import IncomingMessage, MessageRouter
from im_bridge.attachment_store import AttachmentStore


def png(color="red"):
    output=io.BytesIO(); Image.new("RGB",(24,12),color).save(output,format="PNG"); return output.getvalue()


class AttachmentAPITests(unittest.TestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory(); self.addCleanup(self.tmp.cleanup)
        self.config=Config(session=SessionConfig(enabled=True,db_path=str(Path(self.tmp.name)/"session.db")))
        self.config.agent.type="deepagents"
        self.agent=Mock();self.agent.name="synthetic-reception"
        self.agent.execute_reception.return_value=AgentResult(True,text="图片回答",reception_status="answered")
        self.client=TestClient(create_app(self.config,"unused",self.tmp.name,"test-token",self.agent))
        self.client.__enter__();self.addCleanup(self.client.__exit__,None,None,None)
        self.client.headers["X-Desktop-Token"]="test-token"
        self.cid=self.client.post("/conversations").json()["id"]
        self.storage=AttachmentStore(self.config)

    def upload(self,cid=None,data=None,name="a.png",key="upload-1",mime="image/png"):
        return self.client.post(f"/conversations/{cid or self.cid}/attachments",
            files={"file":(name,data if data is not None else png(),mime)},data={"upload_key":key})

    def test_candidate_contract_matches_served_capabilities(self):
        release = json.loads((Path(__file__).resolve().parents[1]/"macos"/"release.json").read_text())
        capabilities = self.client.get("/capabilities").json()
        self.assertEqual(capabilities["api_contract"],release["api_contract"])
        self.assertEqual(capabilities["history_contract"],"paged-v1")
        self.assertIn("attachment_archives",capabilities["features"])

    def test_archive_export_cold_read_repair_restore_and_retention(self):
        from im_bridge.attachment_archive import archive_name
        from unittest.mock import patch
        cid = self.cid
        base = f"/conversations/{cid}"
        aid = self.upload().json()["attachment_id"]
        other = self.client.post("/conversations").json()["id"]
        self.assertTrue(self.client.post(base+"/messages",json={"text":"","parts":[{"type":"image","attachment_id":aid}],
            "client_message_id":"archive-message"}).is_success)
        before = self.client.get(base+"/storage").json()
        self.assertEqual(before["candidates"][0]["references"],1)
        created = self.client.post(base+"/archives", json={"proposal":before["proposal"]})
        self.assertEqual(created.status_code,200,created.text)
        identity = created.json()["id"]
        url = base+"/archives/"+identity
        self.assertEqual(self.client.get(f"/conversations/{other}/archives/{identity}").status_code,404)
        self.assertEqual(self.client.get(url,headers={"X-Desktop-Token":"bad"}).status_code,401)
        export = self.client.get(url).content
        self.assertEqual(self.client.post(base+"/archives",json={"proposal":before["proposal"]}).json()["id"],identity)
        # The synthetic synchronous send can leave a deferred memory job; drain it in this fixture.
        with self.storage._connect() as db:
            if db.execute("SELECT 1 FROM sqlite_master WHERE name='reception_memory_jobs'").fetchone():
                db.execute("UPDATE reception_memory_jobs SET status='succeeded' WHERE conversation_id=?", (cid,))
        archive = self.client.post(url+"/archive")
        self.assertEqual(archive.status_code,200,archive.text)
        self.assertEqual(self.client.post(url+"/archive").status_code,200)
        after = self.client.get(base+"/storage").json()
        self.assertEqual(before["hot_bytes"]-after["hot_bytes"],before["batch_bytes"])
        self.assertEqual(after["archive_bytes"], len(export))
        self.assertEqual(after["candidates"],[])
        self.assertEqual(self.client.delete(url).status_code,409)
        self.assertEqual(self.storage.read(cid,aid,"original")[0],png())
        self.assertTrue(self.storage.read_for_model(cid,aid)[0])
        self.assertEqual(self.client.get(base+"/messages").json()[0]["attachments"][0]["attachment_id"],aid)
        (self.storage.root/archive_name(identity)).unlink()
        self.assertEqual(self.client.get(base+"/attachments/"+aid).status_code,409)
        self.assertEqual(self.client.put(url,content=b"bad").status_code,409)
        self.assertEqual(self.client.put(url,content=export).status_code,200)
        with patch("im_bridge.attachment_archive.MAX_STORAGE_BYTES",1):
            self.assertEqual(self.client.post(url+"/restore").status_code,507)
        self.assertEqual(self.storage.read(cid,aid,"original")[0],png())
        self.assertEqual(self.client.post(url+"/restore").status_code,200)
        self.assertEqual(self.client.post(url+"/restore").status_code,200)
        self.assertEqual(self.storage.read(cid,aid,"original")[0],png())
        self.assertEqual(self.client.delete(url).status_code,200)
        self.assertEqual(self.client.get(base+"/storage").json()["hot_bytes"],before["hot_bytes"])
        self.assertEqual(self.client.get(url).status_code,404)

    def test_checkpoint_or_verified_memory_changed_after_export_requires_a_fresh_proposal(self):
        from im_bridge.engineering_store import EngineeringStore
        self.config.agent.deepagents.memory_commit_mode = "deferred"
        EngineeringStore(self.config)
        self.upload()
        base = f"/conversations/{self.cid}"
        with self.storage._connect() as db:
            db.execute("INSERT INTO agent_conversation_state(conversation_id,agent_thread_id,updated_at) VALUES (?,?,1)",
                       (self.cid,"synthetic-thread"))
        def proposal():
            return self.client.get(base+"/storage").json()["proposal"]
        first = proposal()
        identity = self.client.post(base+"/archives",json={"proposal":first}).json()["id"]
        with self.storage._connect() as db:
            db.execute("UPDATE agent_conversation_state SET last_committed_checkpoint_id='new-checkpoint' WHERE conversation_id=?",(self.cid,))
        self.assertNotEqual(proposal(),first)
        self.assertEqual(self.client.post(base+"/archives/"+identity+"/archive").status_code,409)
        changed = proposal()
        with self.storage._connect() as db:
            db.execute("INSERT INTO reception_memory_versions VALUES (?,1,1)",(self.cid,))
        self.assertNotEqual(proposal(),changed)
        self.assertEqual(self.client.post(base+"/archives",json={"proposal":changed}).status_code,409)

    def test_archive_rechecks_references_busy_work_and_integrity_before_unlink(self):
        from im_bridge.attachment_archive import archive_name
        aid = self.upload().json()["attachment_id"]
        base = f"/conversations/{self.cid}"
        def make():
            page = self.client.get(base+"/storage").json()
            result = self.client.post(base+"/archives",json={"proposal":page["proposal"]})
            self.assertEqual(result.status_code,200,result.text)
            return base+"/archives/"+result.json()["id"]
        first = make()
        store = DesktopStore(self.config)
        with store.connect() as db:
            db.execute("INSERT INTO chat_messages VALUES(NULL,?,'later','user','u','','','ok','[]','generated',1)", (self.cid,))
        self.storage.bind(self.cid,"later",[{"type":"image","attachment_id":aid}])
        self.assertEqual(self.client.post(first+"/archive").status_code,409)
        second = make()
        with store.connect() as db:
            db.execute("INSERT INTO executions VALUES ('work',?,'later','running',0,0,NULL,1,'owner')",(self.cid,))
        self.assertEqual(self.client.post(second+"/archive").status_code,409)
        with store.connect() as db:
            db.execute("UPDATE executions SET state='completed'")
        path = self.storage.root/archive_name(second.rsplit("/",1)[1])
        data = path.read_bytes()
        path.write_bytes(b"damaged")
        self.assertEqual(self.client.post(second+"/archive").status_code,409)
        self.assertEqual(self.storage.read(self.cid,aid,"original")[0],png())
        self.assertEqual(self.client.put(second,content=data).status_code,200)
        # Crash after the cold mapping commits but before unlink finishes.
        from unittest.mock import patch
        import os
        unlink = os.unlink
        def fail_once(name,*args,**kwargs):
            if name == aid+".preview": raise OSError("synthetic interruption")
            return unlink(name,*args,**kwargs)
        with patch("im_bridge.attachment_archive.os.unlink",side_effect=fail_once):
            self.assertEqual(self.client.post(second+"/archive").status_code,507)
        self.assertEqual(self.storage.read(self.cid,aid,"original")[0],png())
        self.assertEqual(self.client.post(second+"/archive").status_code,200)
        self.assertFalse((self.storage.root/(aid+".preview")).exists())

    def test_upload_auth_idempotency_conflict_and_binary_read(self):
        result=self.upload();self.assertEqual(result.status_code,201,result.text)
        item=result.json(); self.assertNotIn(self.tmp.name,json.dumps(item))
        self.assertEqual(self.upload().status_code,200)
        self.assertEqual(self.upload(data=png("blue")).status_code,409)
        path=f"/conversations/{self.cid}/attachments/{item['attachment_id']}"
        original=self.client.get(path+"?mode=original")
        self.assertEqual(original.content,png());self.assertEqual(original.headers["content-type"],"image/png")
        self.client.headers.pop("X-Desktop-Token")
        self.assertEqual(self.upload().status_code,401)
        self.assertEqual(self.client.get(path).status_code,401)
        self.assertEqual(self.client.get("/capabilities").status_code,401)

    def test_only_image_message_history_and_duplicate_stable_id(self):
        aid=self.upload().json()["attachment_id"]
        body={"text":"","parts":[{"type":"image","attachment_id":aid}],"client_message_id":"message-1"}
        path=f"/conversations/{self.cid}/messages"
        self.assertEqual(self.client.post(path,json=body).status_code,200)
        context=self.agent.execute_reception.call_args.kwargs["context"]
        self.assertEqual(context.parts[0].attachment_id,aid)
        self.assertTrue(context.attachment_resolver(aid)[0])
        rows=self.client.get(path).json()
        self.assertEqual(len(rows),2)
        self.assertEqual(rows[0]["attachments"][0]["attachment_id"],aid)
        self.assertEqual(rows[0]["files"],[])
        self.assertNotIn(self.tmp.name,json.dumps(rows))
        self.assertEqual(self.client.post(path,json=body).status_code,200)
        self.assertEqual(self.agent.execute_reception.call_count,1)
        changed={**body,"parts":[{"type":"text","text":"changed"}]}
        self.assertEqual(self.client.post(path,json=changed).status_code,409)

    def test_old_image_history_is_labeled_as_not_expanded_this_turn(self):
        aid=self.upload().json()["attachment_id"]
        path=f"/conversations/{self.cid}/messages"
        self.client.post(path,json={"parts":[{"type":"image","attachment_id":aid}],"client_message_id":"image-first"})
        self.client.post(path,json={"text":"继续聊","client_message_id":"text-next"})
        context=self.agent.execute_reception.call_args.kwargs["context"]
        self.assertIn("本轮未展开原图",context.history[0].text)
        self.assertEqual([p.type for p in context.parts],["text"])

    def test_identical_message_retry_after_image_loss_does_not_rerun_or_require_pixels(self):
        aid=self.upload().json()["attachment_id"]
        body={"parts":[{"type":"image","attachment_id":aid}],"client_message_id":"stable"}
        path=f"/conversations/{self.cid}/messages"
        self.assertEqual(self.client.post(path,json=body).status_code,200)
        (self.storage.root/(aid+".preview")).unlink()
        self.assertEqual(self.client.post(path,json=body).status_code,200)
        self.assertEqual(self.agent.execute_reception.call_count,1)
        changed={"parts":[{"type":"text","text":"different"}],"client_message_id":"stable"}
        self.assertEqual(self.client.post(path,json=changed).status_code,409)

    def test_missing_metadata_keeps_decodable_history_placeholder(self):
        import sqlite3
        aid=self.upload().json()["attachment_id"]
        path=f"/conversations/{self.cid}/messages"
        self.client.post(path,json={"parts":[{"type":"image","attachment_id":aid}]})
        # Simulate external database damage; normal store APIs never delete a referenced row.
        with sqlite3.connect(self.storage.path) as db:
            db.execute("DELETE FROM attachments WHERE attachment_id=?",(aid,))
        response=self.client.get(path)
        self.assertEqual(response.status_code,200)
        item=response.json()[0]["attachments"][0]
        self.assertEqual(item["status"],"unavailable")
        self.assertEqual({k:item[k] for k in ("mime_type","size","width","height")},
                         {"mime_type":"","size":0,"width":0,"height":0})

    def test_cross_conversation_read_and_reference_fail(self):
        aid=self.upload().json()["attachment_id"]
        other=self.client.post("/conversations").json()["id"]
        self.assertEqual(self.client.get(f"/conversations/{other}/attachments/{aid}").status_code,404)
        result=self.client.post(f"/conversations/{other}/messages",json={"parts":[{"type":"image","attachment_id":aid}]})
        self.assertEqual(result.status_code,404)
        self.agent.execute_reception.assert_not_called()

    def test_corrupt_mismatched_oversize_and_malformed_upload(self):
        for data,name,mime,expected in [(b"bad","a.png","image/png",415),(png(),"a.jpg","image/jpeg",415),
            (b"x"*(10*1024*1024+1),"a.png","image/png",413),
            (png(),"../a.png","image/png",422)]:
            with self.subTest(name=name,expected=expected):
                self.assertEqual(self.upload(data=data,name=name,mime=mime).status_code,expected)
        path=f"/conversations/{self.cid}/attachments"
        self.assertEqual(self.client.post(path,content=b"bad",headers={"content-type":"multipart/form-data; boundary=missing"}).status_code,422)
        self.assertEqual(self.client.post(path,content=b"bad",headers={"content-length":str(11*1024*1024)}).status_code,413)
        self.agent.execute_reception.assert_not_called()

    def test_references_preserve_order_and_reject_too_many(self):
        a=self.upload().json()["attachment_id"];b=self.upload(key="other",data=png("blue")).json()["attachment_id"]
        parts=[{"type":"text","text":"Compare"},{"type":"image","attachment_id":b},{"type":"image","attachment_id":a}]
        path=f"/conversations/{self.cid}/messages"
        response=self.client.post(path,json={"text":"Compare","parts":parts})
        self.assertEqual(response.status_code,200,response.text)
        context=self.agent.execute_reception.call_args.kwargs["context"]
        self.assertEqual([p.attachment_id for p in context.parts if p.type=="image"],[b,a])
        self.assertEqual(self.client.post(path,json={"parts":[{"type":"image","attachment_id":a}]*5}).status_code,413)
        self.assertEqual(self.client.post(path,json={"text":"different","parts":parts}).status_code,422)
        self.assertEqual(self.client.post(path,json={"parts":[{"type":"image_url","url":"file:///private"}]}).status_code,422)

    def test_attachment_download_only_after_admission_and_dedup(self):
        router=MessageRouter(self.config,self.agent);self.addCleanup(router.registry.close)
        loader=Mock(return_value=[{"type":"text","text":"synthetic lazy message"}])
        msg=IncomingMessage("dingtalk","","picture","blocked","friend",platform_msg_id="m1",attachment_loader=loader)
        router.desktop_store.save_policy("dingtalk",{"group_mode":"deny","direct_mode":"deny","groups":[],"users":[]})
        router.process(msg);loader.assert_not_called()
        router.desktop_store.save_policy("dingtalk",{"group_mode":"all","direct_mode":"deny","groups":[],"users":[]})
        router.process(msg);router.process(msg)
        self.assertEqual(loader.call_count,1)
        self.assertEqual(self.agent.execute_reception.call_count,1)

    def test_loader_failure_is_visible_and_not_model_input(self):
        router=MessageRouter(self.config,self.agent);self.addCleanup(router.registry.close)
        loader=Mock(side_effect=RuntimeError("PRIVATE_DOWNLOAD_URL"))
        msg=IncomingMessage("desktop","","image","synthetic","owner",platform_msg_id="m1",attachment_loader=loader)
        reply=router.process(msg)
        self.assertEqual(reply.status,"failed")
        self.assertIn("图片",reply.text);self.assertNotIn("PRIVATE_DOWNLOAD_URL",reply.text)
        self.agent.execute_reception.assert_not_called()
        rows=router.desktop_store.messages(router.desktop_store.conversation_id(msg))
        self.assertEqual(len(rows),2)

    def test_old_backend_remains_text_only_and_does_not_need_image_sdk(self):
        self.config.agent.type="codex"
        features = set(self.client.get("/capabilities").json()["features"])
        self.assertTrue(features.isdisjoint({"image_attachments", "file_attachments",
                                            "attachment_archives", "ordered_message_parts"}))
        self.assertEqual(self.upload().status_code,409)

    def test_parts_cannot_bypass_text_or_request_size_limits(self):
        path=f"/conversations/{self.cid}/messages"
        result=self.client.post(path,json={"parts":[{"type":"text","text":"x"*24001}]})
        self.assertEqual(result.status_code,413)
        result=self.client.post(path,content=b" "*(512*1024+1),headers={"content-type":"application/json"})
        self.assertEqual(result.status_code,413)
        self.assertEqual(self.client.get(path).json(),[])
        self.agent.execute_reception.assert_not_called()
