import json,tempfile,unittest
from pathlib import Path
from unittest.mock import AsyncMock,patch
from fastapi.testclient import TestClient
from backend import db,providers,agent,provider_keys,titles,recommendations
from backend import app as mod
from backend.auth import current_user

class Response:
    status_code=200
    def __init__(self,events):self.events=events
    async def __aenter__(self):return self
    async def __aexit__(self,*args):pass
    async def aiter_lines(self):
        for event in self.events:yield 'data: '+json.dumps(event)

class ProvidersTest(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory();self.dbpatch=patch.object(db,'DB_PATH',Path(self.tmp.name)/'test.db');self.dbpatch.start();db.init()
        for uid in (1,2):db.run('INSERT INTO users(id,username,pw_hash,created) VALUES(?,?,?,0)',uid,str(uid),'unused')
        mod.app.dependency_overrides[current_user]=lambda:{'id':1}
        self.client=TestClient(mod.app)
    def tearDown(self):mod.app.dependency_overrides.clear();self.dbpatch.stop();self.tmp.cleanup()
    def create(self,kind='openai'):
        payload={'name':'Test API','kind':kind,'base_url':'https://example.test/v1','api_key':'FAKE_TEST_KEY','max_tokens':4096}
        response=self.client.post('/api/model-connections',json=payload);self.assertEqual(response.status_code,200,response.text)
        return response.json(),payload
    async def test_keys_are_encrypted_masked_owned_and_not_reused_on_new_hosts(self):
        connection,payload=self.create();self.assertTrue(connection['has_key']);self.assertNotIn('key_cipher',connection);self.assertNotIn('api_key',connection)
        row=db.one('SELECT * FROM model_connections WHERE id=?',connection['id'])
        self.assertNotIn('FAKE_TEST_KEY',row['key_cipher']);self.assertEqual(provider_keys.decrypt(row['key_cipher']),'FAKE_TEST_KEY')
        response=self.client.put('/api/model-connections/'+str(connection['id']),json=payload|{'api_key':None,'name':'Updated'})
        self.assertTrue(response.json()['has_key'])
        with self.assertRaises(ValueError):providers.get(connection['id'],2)
        mod.app.dependency_overrides[current_user]=lambda:{'id':2}
        self.assertEqual(self.client.get('/api/model-connections').json(),[])
        self.assertEqual(self.client.put('/api/model-connections/'+str(connection['id']),json=payload).status_code,404)
        mod.app.dependency_overrides[current_user]=lambda:{'id':1}
        response=self.client.put('/api/model-connections/'+str(connection['id']),json=payload|{'base_url':'https://other.test/v1','api_key':None})
        self.assertFalse(response.json()['has_key'])
    async def test_connections_have_no_saved_model_and_recurring_tasks_need_one(self):
        connection,_=self.create();self.assertNotIn('model',connection)
        task={'connection_id':connection['id'],'title':'Daily','prompt':'Hi','kind':'daily','spec':{'time':'08:00'},'reasoning_level':'xhigh'}
        self.assertEqual(self.client.post('/api/tasks',json=task).status_code,400)
        self.assertEqual(self.client.post('/api/tasks',json=task|{'model':'test-model'}).status_code,200)
        options=db.one('SELECT options FROM tasks WHERE kind IS NOT NULL')['options']
        self.assertEqual(options['model'],'test-model');self.assertEqual(options['reasoning_level'],'xhigh')
        legacy=db.run("INSERT INTO model_connections(user_id,name,kind,base_url,model) VALUES(1,'Old','openai','https://example.test/v1','old-model')")
        self.assertEqual(providers.get(legacy,1)['model'],'old-model');self.assertEqual(providers.get(legacy,1,'other')['model'],'other')
    async def test_remote_chat_works_when_local_model_is_unloaded(self):
        connection,_=self.create();seen=[]
        async def fake(history,**kwargs):seen.append((history,kwargs));return {'role':'assistant','content':'Remote reply','steps':[]}
        with patch.object(mod.model_manager,'desired_loaded',False),patch.object(mod.model_manager,'lease',side_effect=AssertionError('Do not load locally')),patch.object(agent,'run_agent',fake):
            response=self.client.post('/api/chat',json={'connection_id':connection['id'],'content':'Hello','web':False,'mcp':False})
            self.assertEqual(response.status_code,400,response.text)
            response=self.client.post('/api/chat',json={'connection_id':connection['id'],'model':'test-model','content':'Hello','web':False,'mcp':False})
            self.assertEqual(response.status_code,200,response.text)
        self.assertEqual(seen[0][1]['connection']['model'],'test-model')
        self.assertEqual(seen[0][1]['connection']['api_key'],'FAKE_TEST_KEY')
        self.assertIn('test-model',seen[0][0][0]['content'])
        self.assertNotIn('Qwen4',seen[0][0][0]['content'])
        chat=db.one('SELECT * FROM chats');self.assertEqual(chat['connection_id'],connection['id']);self.assertEqual(chat['model_label'],'test-model');self.assertNotIn('FAKE_TEST_KEY',json.dumps(chat))
    async def test_remote_auxiliary_work_does_not_use_unrelated_local_chats(self):
        import time
        connection,_=self.create();now=time.time()
        db.run('INSERT INTO chats(id,user_id,title,updated,messages) VALUES(?,1,?,?,?)','local','Local',now-180,[{'role':'user','content':'LOCAL_ONLY_SECRET'}])
        db.run('INSERT INTO chats(id,user_id,title,updated,messages,connection_id,model_label) VALUES(?,1,?,?,?,?,?)','remote','Remote',now-120,[{'role':'user','content':'REMOTE_SHARED'}],connection['id'],'test-model')
        with patch.object(agent,'run_agent',AsyncMock(return_value={'content':'Remote title'})) as generate:
            await titles.tick(remote_only=True)
            self.assertEqual(generate.await_count,1)
        self.assertEqual(db.one('SELECT title_initial FROM chats WHERE id=?','local')['title_initial'],0)
        self.assertEqual(db.one('SELECT title FROM chats WHERE id=?','remote')['title'],'Remote title')
        items=[{'title':'Next step','description':'Continue','prompt':'Continue this topic'}]*4
        with patch.object(agent,'run_agent',AsyncMock(return_value={'content':json.dumps(items)})) as generate:
            await recommendations.tick(remote_only=True)
            self.assertEqual(generate.await_count,1)
            self.assertNotIn('LOCAL_ONLY_SECRET',json.dumps(generate.call_args.args[0]))
            self.assertIn('REMOTE_SHARED',json.dumps(generate.call_args.args[0]))
    async def test_background_titles_use_the_most_recent_model_only(self):
        import time
        connection,_=self.create();now=time.time()
        for cid,model,age in (('old','model-a',900),('new','model-b',600)):
            db.run('INSERT INTO chats(id,user_id,title,updated,messages,connection_id,model_label) VALUES(?,1,?,?,?,?,?)',cid,'x',now-age,[{'role':'user','content':'hi'}],connection['id'],model)
        with patch.object(agent,'run_agent',AsyncMock(return_value={'content':'A title'})) as generate:
            await titles.tick(remote_only=True)
        self.assertEqual(generate.await_count,2)
        self.assertEqual({call.kwargs['connection']['model'] for call in generate.await_args_list},{'model-b'})
    async def test_glm_box_markers_are_stripped_from_replies(self):
        chunks=['<|begin_of_box|>','Hello ','world<|end_','of_box|>']
        async def fake_stream(*args,**kwargs):
            for text in chunks:yield {'choices':[{'delta':{'content':text},'finish_reason':None}]}
        seen=[]
        async def on_event(kind,payload):seen.append((kind,payload))
        connection={'kind':'openai','model':'glm','base_url':'https://example.test/v1','api_key':'','reasoning_mode':'none','max_tokens':1024}
        with patch.object(providers,'stream',fake_stream):
            result=await agent.run_agent([{'role':'system','content':'x'},{'role':'user','content':'hi'}],settings={},web=False,think=False,use_mcp=False,budget=0,on_event=on_event,connection=connection)
        self.assertEqual(result['content'],'Hello world')
        self.assertNotIn('<|begin_of_box|>',''.join(p for k,p in seen if k=='content'))
        self.assertEqual(titles.clean_title('<|begin_of_box|>Quick Update<|end_of_box|>'),'Quick Update')
    async def test_requests_are_fitted_to_the_loaded_context(self):
        connection={'kind':'openai','model':'glm','base_url':'https://example.test/v1','api_key':'','reasoning_mode':'none','max_tokens':1024}
        app_tool={'type':'function','function':{'name':'app_tool','description':'x'*30000,'parameters':{'type':'object','properties':{}}}}
        history=[{'role':'system','content':'s'},{'role':'user','content':'hi'}]
        async def emit(*args):pass
        for limit,expect in ((None,['web_search','open_url','app_tool']),(100000,['web_search','open_url','app_tool']),(8192,['web_search','open_url'])):
            tools=agent.WEB_TOOLS+[app_tool];body={'tools':tools};msg={'steps':[]}
            with patch.object(providers,'loaded_context',AsyncMock(return_value=limit)):
                kept,size,_=await agent._fit_context(None,connection,history,body,tools,{'app_tool':None},msg,emit)
            self.assertEqual(size,limit)
            self.assertEqual([t['function']['name'] for t in kept],expect)
            self.assertEqual(bool(msg['steps']),limit==8192)
        self.assertIn('8,192-token context',msg['steps'][0]['text'])
        # The same notice isn't repeated once an earlier reply in the chat showed it.
        tools=agent.WEB_TOOLS+[app_tool];body={'tools':tools};quiet={'steps':[]}
        with patch.object(providers,'loaded_context',AsyncMock(return_value=8192)):
            kept,_,_=await agent._fit_context(None,connection,history,body,tools,{'app_tool':None},quiet,emit,{msg['steps'][0]['text']})
        self.assertEqual([t['function']['name'] for t in kept],['web_search','open_url']);self.assertEqual(quiet['steps'],[])
        with patch.object(providers,'loaded_context',AsyncMock(return_value=1024)),self.assertRaisesRegex(RuntimeError,'Raise the model'):
            await agent._fit_context(None,connection,[{'role':'user','content':'y'*20000}],{},[],{},{'steps':[]},emit)
    async def test_remote_incognito_still_does_not_persist(self):
        connection,_=self.create();seen=[]
        async def fake(history,**kwargs):seen.append(kwargs);return {'role':'assistant','content':'Private reply','steps':[]}
        with patch.object(mod.model_manager,'desired_loaded',False),patch.object(mod.model_manager,'lease',side_effect=AssertionError('Do not load locally')),patch.object(agent,'run_agent',fake):
            response=self.client.post('/api/incognito/chat',json={'incognito':True,'connection_id':connection['id'],'model':'test-model','incognito_history':[{'role':'user','content':'Secret'}]})
            self.assertEqual(response.status_code,200,response.text)
        self.assertIsNone(seen[0]['user_id']);self.assertFalse(seen[0]['use_memory'])
        self.assertEqual(db.one('SELECT COUNT(*) n FROM chats')['n'],0)
        self.assertEqual(db.one('SELECT COUNT(*) n FROM usage_events')['n'],0)

    async def test_openai_adapter_sends_portable_parameters(self):
        connection={'kind':'openai','model':'test-model','base_url':'https://example.test/v1','api_key':'FAKE','reasoning_mode':'none','max_tokens':1024}
        captured=[]
        class Client:
            def stream(self,*args,**kwargs):captured.append((args,kwargs));return Response([{'choices':[{'delta':{'content':'Hello'},'finish_reason':'stop'}]}])
        body={'messages':[{'role':'user','content':'Hi'}],'temperature':0.7,'top_k':20,'chat_template_kwargs':{'enable_thinking':False,'reasoning_effort':'off'}}
        result=[event async for event in providers.completions(Client(),connection,body)]
        outgoing=captured[0][1]['json'];self.assertEqual(outgoing['model'],'test-model');self.assertNotIn('top_k',outgoing);self.assertNotIn('chat_template_kwargs',outgoing)
        self.assertEqual(captured[0][1]['headers']['Authorization'],'Bearer FAKE');self.assertEqual(result[0]['choices'][0]['delta']['content'],'Hello')
    async def test_temperature_reaches_local_servers_only(self):
        body={'messages':[{'role':'user','content':'Hi'}],'temperature':0.8,'chat_template_kwargs':{'enable_thinking':False,'reasoning_effort':'off'}}
        for kind,url,mode,sent in (('openai','http://100.101.2.3:11500/v1','openai',True),('openai','http://pc.tail1.ts.net/v1','auto',True),
                                   ('llama','http://192.168.1.5:8080/v1','openai',True),('openai','https://api.example.com/v1','openai',False),
                                   ('openai','http://100.200.2.3/v1','auto',False)):
            captured=[]
            class Client:
                def stream(self,*args,**kwargs):captured.append(kwargs['json']);return Response([{'choices':[{'delta':{'content':'Hello'},'finish_reason':'stop'}]}])
            connection={'kind':kind,'model':'m','base_url':url,'api_key':'','reasoning_mode':mode,'max_tokens':100}
            [event async for event in providers._send(Client(),connection,body)]
            self.assertEqual(captured[0].get('temperature'),0.8 if sent else None,url)
    async def test_native_anthropic_images_tools_thinking_signatures_and_usage(self):
        connection={'kind':'anthropic','model':'claude-test','base_url':'https://example.test/v1','api_key':'FAKE','reasoning_mode':'anthropic_adaptive','max_tokens':4096}
        first=[{'type':'message_start','message':{'usage':{'input_tokens':10,'cache_read_input_tokens':2,'cache_creation_input_tokens':3,'output_tokens':0}}},
               {'type':'content_block_start','index':0,'content_block':{'type':'thinking','thinking':'','signature':''}},
               {'type':'content_block_delta','index':0,'delta':{'type':'thinking_delta','thinking':'Check the tool'}},
               {'type':'content_block_delta','index':0,'delta':{'type':'signature_delta','signature':'signed-thinking'}},
               {'type':'content_block_stop','index':0},
               {'type':'content_block_start','index':1,'content_block':{'type':'tool_use','id':'tool-1','name':'web_search','input':{}}},
               {'type':'content_block_delta','index':1,'delta':{'type':'input_json_delta','partial_json':'{"query":"test"}'}},
               {'type':'content_block_stop','index':1},
               {'type':'message_delta','delta':{'stop_reason':'tool_use'},'usage':{'output_tokens':4}},{'type':'message_stop'}]
        second=[{'type':'message_start','message':{'usage':{'input_tokens':12,'output_tokens':0}}},
                {'type':'content_block_start','index':0,'content_block':{'type':'text','text':''}},
                {'type':'content_block_delta','index':0,'delta':{'type':'text_delta','text':'Done'}},
                {'type':'content_block_stop','index':0},
                {'type':'message_delta','delta':{'stop_reason':'end_turn'},'usage':{'output_tokens':3}},{'type':'message_stop'}]
        calls=[]
        class Client:
            def __init__(self,*args,**kwargs):pass
            async def __aenter__(self):return self
            async def __aexit__(self,*args):pass
            def stream(self,*args,**kwargs):calls.append(kwargs);return Response(first if len(calls)==1 else second)
        image='data:image/png;base64,aGVsbG8='
        history=[{'role':'system','content':'Test system'},{'role':'user','content':[{'type':'text','text':'Look'},{'type':'image_url','image_url':{'url':image}}]}]
        with patch.object(agent.httpx,'AsyncClient',Client),patch.object(agent,'_run_tool',AsyncMock(return_value='Tool result')):
            result=await agent.run_agent(history,settings={},web=True,think=True,use_mcp=False,budget=2,user_id=1,connection=connection,reasoning_level='high')
        self.assertEqual(result['content'],'Done');self.assertEqual(result['reasoning'],'Check the tool')
        self.assertEqual(calls[0]['json']['messages'][0]['content'][2]['source']['type'],'base64')
        self.assertEqual(calls[1]['json']['messages'][1]['content'][0]['signature'],'signed-thinking')
        self.assertEqual(calls[1]['json']['messages'][2]['content'][0]['type'],'tool_result')
        self.assertEqual(calls[0]['headers']['anthropic-version'],'2023-06-01')
        totals=db.one('SELECT SUM(prompt_tokens) p,SUM(completion_tokens) c FROM usage_events');self.assertEqual((totals['p'],totals['c']),(27,7))

if __name__=='__main__':unittest.main()
