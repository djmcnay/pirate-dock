import ast, asyncio, json, os, re, tempfile, time, unittest
from pathlib import Path
from unittest.mock import AsyncMock, patch
from types import SimpleNamespace
from fastapi import HTTPException
from pydantic import BaseModel, Field
import httpx

SERVER=Path(__file__).resolve().parents[1]/'scripts/server.py'
def load():
 tree=ast.parse(SERVER.read_text())
 nodes=[n for n in tree.body if isinstance(n,(ast.FunctionDef,ast.AsyncFunctionDef,ast.ClassDef)) and (getattr(n,'name','').startswith(('_queue','_action','_payload')) or getattr(n,'name','') in ('_prune_old_logs','QueueActionRequest','queue_pause','queue_resume','queue_transfer','queue_delete'))]
 for n in nodes:n.decorator_list=[]
 ns=dict(Path=Path,BaseModel=BaseModel,Field=Field,HTTPException=HTTPException,httpx=httpx,asyncio=asyncio,re=re,json=json,os=os,time=time,DOWNLOAD_DIR=Path('/downloads'))
 exec(compile(ast.Module(body=nodes,type_ignores=[]),str(SERVER),'exec'),ns)
 return ns
class ActionTests(unittest.TestCase):
 def test_queue_exposes_files(self):
  ns=load(); row=ns['_queue_item']({}, {'gid':'abc','files':[{'path':'/downloads/pack/movie.mkv','length':'2048','completedLength':'1024'}]})
  self.assertEqual(row.get('files'),[{'path':'pack/movie.mkv','length':2048,'completed':1024}])
 def test_no_live_files_are_unknown(self):
  self.assertEqual(load()['_queue_item']({},None).get('files'),[])
class EndpointTests(unittest.TestCase):
 def test_pause_and_resume_use_exact_gid(self):
  ns=load()
  self.assertIn('queue_pause',ns)
  for name,method in [('queue_pause','pause'),('queue_resume','unpause')]:
   ns['_action_rpc']=AsyncMock(return_value='abc')
   asyncio.run(ns[name]('job',ns['QueueActionRequest'](gid='0123456789abcdef')))
   self.assertEqual(ns['_action_rpc'].call_args.args,('job','0123456789abcdef',method))
 def test_delete_requires_confirmation(self):
  ns=load(); self.assertIn('queue_delete',ns)
  with self.assertRaises(HTTPException) as e:
   asyncio.run(ns['queue_delete']('job',ns['QueueActionRequest'](gid='0123456789abcdef')))
  self.assertEqual(e.exception.status_code,400)
 def test_transfer_requires_completed_payload(self):
  ns=load(); self.assertIn('queue_transfer',ns)
  ns['_action_job']=AsyncMock(return_value=({}, {'aria2_status':'active'}))
  with self.assertRaises(HTTPException) as e:
   asyncio.run(ns['queue_transfer']('job',ns['QueueActionRequest'](gid='0123456789abcdef')))
  self.assertEqual(e.exception.status_code,409)
 def test_missing_job_is_not_actionable(self):
  ns=load(); self.assertIn('_action_job',ns)
  ns['_load_torrent_status_jobs']=lambda:{}
  with self.assertRaises(HTTPException) as e:asyncio.run(ns['_action_job']('missing','0123456789abcdef'))
  self.assertEqual(e.exception.status_code,404)
class PayloadPathTests(unittest.TestCase):
 def test_pad_entries_are_actionable(self):
  with tempfile.TemporaryDirectory() as tmp:
   root=Path(tmp); (root/'item').mkdir()
   (root/'item'/'movie.mkv').write_bytes(b'video'); (root/'item'/'.pad').write_bytes(b'')
   ns=load(); ns['DOWNLOAD_DIR']=root
   paths=ns['_payload_paths']({'files':[{'path':'item/movie.mkv'},{'path':'item/.pad'}]})
   self.assertEqual([p.name for p in paths],['movie.mkv','.pad'])
 def test_other_dot_parts_are_rejected(self):
  with tempfile.TemporaryDirectory() as tmp:
   root=Path(tmp); (root/'.hidden').mkdir(); (root/'.hidden'/'file.bin').write_bytes(b'x')
   ns=load(); ns['DOWNLOAD_DIR']=root
   with self.assertRaises(HTTPException) as e:
    ns['_payload_paths']({'files':[{'path':'.hidden/file.bin'}]})
   self.assertEqual(e.exception.status_code,409)
class DeleteCleanupTests(unittest.TestCase):
 def _ns(self,root):
  ns=load(); ns['DOWNLOAD_DIR']=root
  ns['_action_job']=AsyncMock(return_value=({}, {'aria2_status':'complete','files':[{'path':'item/movie.mkv'},{'path':'item/.pad'}]}))
  ns['_action_rpc']=AsyncMock(return_value='ok')
  ns['get_queue']=AsyncMock(return_value={'jobs':[]})
  return ns
 def test_delete_clears_resume_control_and_empty_folders(self):
  with tempfile.TemporaryDirectory() as tmp:
   root=Path(tmp); item=root/'item'; (item/'empty').mkdir(parents=True)
   (item/'movie.mkv').write_bytes(b'video'); (item/'.pad').write_bytes(b'')
   (root/'item.aria2').write_bytes(b'control')
   ns=self._ns(root)
   result=asyncio.run(ns['queue_delete']('job',ns['QueueActionRequest'](gid='0123456789abcdef',confirm=True)))
   self.assertFalse((item/'movie.mkv').exists()); self.assertFalse((item/'.pad').exists())
   self.assertFalse((root/'item.aria2').exists()); self.assertFalse(item.exists())
   self.assertIn('2 payload files',result['message'])
   self.assertIn('1 resume controls',result['message'])
   self.assertIn('2 empty folders',result['message'])
 def test_delete_keeps_non_empty_folder(self):
  with tempfile.TemporaryDirectory() as tmp:
   root=Path(tmp); item=root/'item'; item.mkdir()
   (item/'movie.mkv').write_bytes(b'video'); (item/'keep.txt').write_bytes(b'keep')
   (item/'.pad').write_bytes(b'')
   (root/'item.aria2').write_bytes(b'control')
   ns=self._ns(root)
   asyncio.run(ns['queue_delete']('job',ns['QueueActionRequest'](gid='0123456789abcdef',confirm=True)))
   self.assertFalse((item/'movie.mkv').exists()); self.assertTrue((item/'keep.txt').exists())
   self.assertFalse((root/'item.aria2').exists())
class PruneOldLogsTests(unittest.TestCase):
 def test_prune_removes_only_old_aria2_logs(self):
  with tempfile.TemporaryDirectory() as tmp:
   root=Path(tmp); old=root/'.aria2-old.log'; new=root/'.aria2-new.log'; other=root/'other.log'
   for p in (old,new,other): p.write_text('x')
   stale=time.time()-8*86400
   os.utime(old,(stale,stale)); os.utime(other,(stale,stale))
   ns=load(); ns['DOWNLOAD_DIR']=root
   self.assertEqual(ns['_prune_old_logs'](),1)
   self.assertFalse(old.exists()); self.assertTrue(new.exists()); self.assertTrue(other.exists())
 def test_prune_ignores_symlinked_logs(self):
  with tempfile.TemporaryDirectory() as tmp:
   root=Path(tmp); target=root/'target.log'; target.write_text('x')
   link=root/'.aria2-link.log'; link.symlink_to(target)
   stale=time.time()-8*86400; os.utime(target,(stale,stale))
   ns=load(); ns['DOWNLOAD_DIR']=root
   self.assertEqual(ns['_prune_old_logs'](),0)
   self.assertTrue(link.exists()); self.assertTrue(target.exists())
if __name__=='__main__':unittest.main()
